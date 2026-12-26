"""Codex hook installation and trust use a sandboxed JSON-RPC app-server."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shlex
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from contextlib import chdir, redirect_stdout
from dataclasses import replace
from pathlib import Path
from threading import Thread
from typing import cast, override
from unittest import mock
from uuid import uuid4

from scripts.copies.test_copy_guard import argv_policy_cases, repair_policy_cases, shell_policy_cases, unresolved_policy_cases

from scripts.agents import member_launch
from scripts.astra import astra_work
from scripts.hooks import codex_hooks
from scripts.lib import process_supervisor
from scripts.lib.fork_command_test_support import shell_request
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production.cli_fixture import invoke_cli, process_boundary, process_boundary_for_case
from scripts.production import staff
from scripts.production.staff_test_support import fixture_runtime_id, isolated_staff_file
from scripts.production.test_holds import write_holds_config


INSTALLER = Path(__file__).with_name("codex_hooks.py")
# The driver has one fixture environment and one working folder for the batch.
POLICY_DRIVER = r"""
import io, json, os, sys
from pathlib import Path
from unittest.mock import patch
from scripts.copies import copy_guard
from scripts.production.cli_fixture import invoke_cli

def main():
    copy_guard.main(claude=False)
    return 0

script = sys.argv[1]
assert Path(script).resolve() == Path(copy_guard.__file__).resolve(), script
environment = dict(os.environ)
cwd = Path.cwd()
results = []
for payload in json.load(sys.stdin):
    with patch.object(sys, 'stdin', io.StringIO(payload)):
        result = invoke_cli(copy_guard, main, [], environment, cwd)
    results.append([result.returncode, result.stdout, result.stderr])
print(json.dumps(results))
"""
FN_COMMAND = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/hooks/post-tool-use-fn-length.py"'
RETIRED_COMMAND = FN_COMMAND.replace("fn-length", "mul-add")
FN_HANDLER: dict[str, object] = {"type": "command", "command": FN_COMMAND, "timeout": 10}
BERTH_COMMAND = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/hooks/pre-tool-use-berth.py"'
BERTH_GROUP: dict[str, object] = {"matcher": "apply_patch",
                                  "hooks": [{"type": "command", "command": BERTH_COMMAND, "timeout": 30}]}
GUARD_COMMAND = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/hooks/../copies/copy_guard.py"'
GUARD_GROUP: dict[str, object] = {"matcher": "Bash",
                                  "hooks": [{"type": "command", "command": GUARD_COMMAND, "timeout": 10}]}
HOLD_COMMAND = '"$HOME/.claude/scripts/hooks/pre-tool-use-build-hold-guard.sh"'
HOLD_GROUP: dict[str, object] = {"matcher": "Bash",
                                "hooks": [{"type": "command", "command": HOLD_COMMAND, "timeout": 10}]}
TRANSCRIPT_COMMAND = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/hooks/pre-tool-use-transcript-guard.py"'
TRANSCRIPT_GROUP: dict[str, object] = {"matcher": "Bash",
                                      "hooks": [{"type": "command", "command": TRANSCRIPT_COMMAND, "timeout": 10}]}
TRANSCRIPT_PATCH_GROUP: dict[str, object] = {"matcher": "apply_patch",
                                            "hooks": [{"type": "command", "command": TRANSCRIPT_COMMAND, "timeout": 10}]}


def role_group(event: str, timeout: int, matcher: str = "*") -> dict[str, object]:
    command = ('[ "${HERDR_AGENT_PANE:-}" != 1 ] || [ -n "${UNIT_TEAM_ROLE:-}" ] || exec "$HOME/.claude/scripts/lib/py" '
               f'"$HOME/.claude/scripts/hooks/hook_dispatch.py" {event} directors')
    return {"matcher": matcher, "hooks": [{"type": "command", "command": command, "timeout": timeout}]}


PRE_GROUPS = [BERTH_GROUP, GUARD_GROUP, HOLD_GROUP, TRANSCRIPT_GROUP, TRANSCRIPT_PATCH_GROUP,
              role_group("codex_pre_tool_use", 3060, "Bash")]
BERTH_SHELL_COMMAND = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/hooks/post-tool-use-berth.py"'
BERTH_SHELL_GROUP: dict[str, object] = {"matcher": "Bash",
                                        "hooks": [{"type": "command", "command": BERTH_SHELL_COMMAND, "timeout": 30}]}
STE_COMMAND = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/hooks/session-start-ste.py"'
STE_GROUP: dict[str, object] = {"matcher": "*",
                               "hooks": [{"type": "command", "command": STE_COMMAND, "timeout": 10}]}
QUEUE_COMMAND = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/hooks/codex-queue-drain.py"'
QUEUE_GROUP: dict[str, object] = {"matcher": "*",
                                "hooks": [{"type": "command", "command": QUEUE_COMMAND, "timeout": 10}]}
STAFF_START_COMMAND = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/hooks/codex_hooks.py" session-start'
STAFF_START_GROUP: dict[str, object] = {"matcher": "*",
    "hooks": [{"type": "command", "command": STAFF_START_COMMAND, "timeout": 10}]}
POST_TOOL_GROUP_COUNT = sum(hook.event == "PostToolUse" for hook in codex_hooks.HOOKS)
WATCH_COMMAND = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/hooks/post-tool-use-self-edit-watch.py"'
WATCH_GROUP: dict[str, object] = {"matcher": "apply_patch",
                                 "hooks": [{"type": "command", "command": WATCH_COMMAND, "timeout": 60}]}
COMPACTION_COMMAND = ('"$HOME/.claude/scripts/lib/py" '
                      '"$HOME/.claude/scripts/hooks/pre-compact-marker.py" --family codex')
COMPACTION_GROUP: dict[str, object] = {"matcher": "*",
    "hooks": [{"type": "command", "command": COMPACTION_COMMAND, "timeout": 10}]}
GOAL_CARD_COMMAND = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/hooks/goal_card.py"'
CLEAR_TURN_COMMAND = codex_hooks.PROMPT_COMMAND
CLEAR_END_COMMAND = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/hooks/compaction-marker-clear.py"'
CLEAR_TURN_GROUP: dict[str, object] = {"matcher": "*",
    "hooks": [{"type": "command", "command": CLEAR_TURN_COMMAND, "timeout": 10}]}
DIRECTOR_HOLD_COMMAND = ('"$HOME/.claude/scripts/lib/py" '
                         '"$HOME/.claude/scripts/hooks/conversation_pause.py" codex-director-hold')
CLEAR_END_GROUP: dict[str, object] = {"matcher": "*",
    "hooks": [{"type": "command", "command": CLEAR_END_COMMAND, "timeout": 10}]}
TURN_END_COMMAND = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/hooks/../herdr/turn_end.py"'
TURN_END_GROUP: dict[str, object] = {"matcher": "*",
    "hooks": [{"type": "command", "command": TURN_END_COMMAND, "timeout": 10}]}
LIFECYCLE_GROUPS = {"SessionStart": [STE_GROUP, QUEUE_GROUP, STAFF_START_GROUP, role_group("codex_role_start", 50)],
                    "SubagentStart": [STE_GROUP], "PreCompact": [COMPACTION_GROUP],
                    "UserPromptSubmit": [CLEAR_TURN_GROUP, role_group("codex_role_prompt", 30)],
                    "PostCompact": [CLEAR_END_GROUP], "Stop": [TURN_END_GROUP, role_group("codex_stop", 30)],
                    "SessionEnd": [role_group("codex_session_end", 3)]}


INTERRUPTED_REMOVAL = """import os, runpy, signal, sys
from pathlib import Path
from scripts.lib import atomic_file

stop_point, journal_name, registry_name, *installer = sys.argv[1:]
journal = Path(journal_name)
registry = Path(registry_name)
write_text_atomic = atomic_file.write_text_atomic
sync_folder = atomic_file.sync_folder
latest_registry = registry.read_bytes()
journal_writes = 0
registry_writes = 0
journal_stop = {"after journal write": 1, "after normalization journal": 1, "after migration journal": 2}
registry_stop = {"after registry replacement": 1, "after normalization replacement": 1, "after final replacement": 2}

def stop_installer():
    os.kill(os.getpid(), signal.SIGKILL)

def write_then_stop(path, *args, **kwargs):
    global journal_writes
    write_text_atomic(path, *args, **kwargs)
    if path == journal:
        journal_writes += 1
        if journal_writes == journal_stop.get(stop_point):
            stop_installer()
    if stop_point == "after recovery record" and path.name.startswith(".codex-hooks-install-recovery-"):
        stop_installer()

def sync_then_stop(folder):
    global latest_registry, registry_writes
    sync_folder(folder)
    if folder == registry.parent:
        content = registry.read_bytes()
        if content != latest_registry:
            latest_registry = content
            registry_writes += 1
            if registry_writes == registry_stop[stop_point]:
                stop_installer()

def stop_before_unlink(event, args):
    if event == "os.remove" and args[0] == journal_name:
        stop_installer()

if stop_point.startswith("after trust write"):
    os.environ["STUB_INTERRUPT_INSTALLER"] = str(os.getpid())
    if ":" in stop_point:
        _, home, write = stop_point.split(":")
        os.environ["STUB_INTERRUPT_HOME"] = home
        os.environ["STUB_INTERRUPT_WRITE"] = write
elif stop_point == "before journal removal":
    sys.addaudithook(stop_before_unlink)
elif stop_point in registry_stop:
    atomic_file.sync_folder = sync_then_stop
else:
    atomic_file.write_text_atomic = write_then_stop

# run_module reads the installer bytecode; run_path compiles the source again in each child.
sys.argv = installer
runpy.run_module("scripts.hooks.codex_hooks", run_name="__main__", alter_sys=True)
"""

STUB = r'''#!__PYTHON__ -IS
import hashlib
import json
import os
import re
import signal
import sys

home = os.environ["CODEX_HOME"]
state_files = json.loads(os.environ.get("STUB_ACCOUNT_STATES", "{}"))
state_file = state_files.get(home, os.environ["STUB_STATE"])
hooks_file = os.path.join(home, "hooks.json")

def load_state():
    if os.path.exists(state_file):
        with open(state_file) as source:
            return json.load(source)
    return {"trust": {}, "calls": []}

def save_state(state):
    with open(state_file, "w") as target:
        target.write(json.dumps(state))

def read_config(state, params):
    config = {"hooks": {"state": {key: {"trusted_hash": value} for key, value in state["trust"].items()}}}
    for key in state.get("disabled", []):
        config["hooks"]["state"].setdefault(key, {})["enabled"] = False
    for key, fields in state.get("extra_settings", {}).items():
        config["hooks"]["state"].setdefault(key, {}).update(fields)
    user_config = os.path.join(os.path.dirname(hooks_file), "config.toml")
    layer = {"name": {"type": "user", "file": user_config}, "version": "fixture",
             "config": config, "disabledReason": None}
    return {"config": config, "origins": {}, "layers": [layer] if params.get("includeLayers") else None}

def write_trust(state, edits):
    for edit in edits:
        path, strategy, value = edit["keyPath"], edit["mergeStrategy"], edit["value"]
        if path == "hooks.state" and strategy == "upsert":
            for key, record in value.items():
                state["trust"][key] = record["trusted_hash"]
        elif path.startswith("hooks.state.") and strategy == "replace":
            key = json.loads(path.removeprefix("hooks.state."))
            if value is None:
                state["trust"].pop(key, None)
            elif "trusted_hash" in value:
                state["trust"][key] = value["trusted_hash"]
            else:
                state["trust"].pop(key, None)
            if value is None or value.get("enabled") is not False:
                if key in state.get("disabled", []):
                    state["disabled"].remove(key)
            elif key not in state.setdefault("disabled", []):
                state["disabled"].append(key)
            extras = state.setdefault("extra_settings", {})
            fields = {field: setting for field, setting in (value or {}).items()
                      if field not in ("enabled", "trusted_hash")}
            if fields:
                extras[key] = fields
            else:
                extras.pop(key, None)
        else:
            raise RuntimeError("unexpected trust edit")

def hooks_list(state, params):
    if not os.path.exists(hooks_file):
        return {"data": [{"hooks": []}]}
    with open(hooks_file) as source:
        config = json.load(source)
    for kind in ("warnings", "errors"):
        message = os.environ.get("STUB_LIST_" + kind.upper())
        if message:
            return {"data": [{"hooks": [], kind: [message]}]}
    disabled_command = os.environ.get("STUB_DISABLED_COMMAND")
    disabled_workspace = os.environ.get("STUB_DISABLED_WORKSPACE")
    if disabled_workspace and disabled_workspace not in params.get("cwds", []):
        disabled_command = None
    entries = []
    for event, groups in config.get("hooks", {}).items():
        for group_index, group in enumerate(groups):
            matcher = group.get("matcher", "")
            for handler_index, handler in enumerate(group.get("hooks", [])):
                if "timeout" in handler and type(handler["timeout"]) is not int:
                    return {"data": [{"hooks": [], "warnings": [
                        f"failed to parse hooks config {hooks_file}: invalid type: map, expected u64"
                    ], "errors": []}]}
                event_key = re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()
                key = f"{hooks_file}:{event_key}:{group_index}:{handler_index}"
                material = json.dumps([event, matcher, handler], sort_keys=True)
                current_hash = hashlib.sha256(material.encode()).hexdigest()
                recorded_hash = state["trust"].get(key)
                status = ("untrusted" if recorded_hash is None else
                          "trusted" if recorded_hash == current_hash else "modified")
                entries.append({
                    "key": key, "eventName": event[:1].lower() + event[1:],
                    "matcher": None if event in ("UserPromptSubmit", "Stop") else matcher,
                    "handlerType": handler.get("type"),
                    "command": handler.get("command"),
                    "timeoutSec": handler.get("timeout"),
                    "sourcePath": hooks_file,
                    "currentHash": current_hash, "trustStatus": status,
                    "enabled": key not in state.get("disabled", []) and os.environ.get("STUB_DISABLED") != "1" and
                               disabled_command != handler.get("command"),
                })
                if os.environ.get("STUB_CHANGED_COMMAND") == handler.get("command"):
                    entries[-1][os.environ["STUB_LIST_FIELD"]] = json.loads(os.environ["STUB_LIST_VALUE"])
    return {"data": [{"hooks": entries, "warnings": [], "errors": []}]}

state = load_state()
state.setdefault("trust", {})
state.setdefault("calls", [])
state["argv"] = sys.argv[1:]
state["cwd"] = os.getcwd()
state["codex_home"] = os.environ["CODEX_HOME"]
save_state(state)
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request.get("method")
    params = request.get("params", {})
    state = load_state()
    state["calls"].append({"method": method, "params": params})
    save_state(state)
    if method == "initialize":
        result = {"userAgent": "stub"}
    elif method == "hooks/list":
        result = hooks_list(state, params)
    elif method == "config/read":
        result = read_config(state, params)
    elif method == "config/batchWrite":
        if os.environ.get("STUB_REFUSE") == "1":
            print(json.dumps({"id": request["id"], "error": {
                "code": -32602, "message": "invalid config key: hooks.state"
            }}), flush=True)
            continue
        write_trust(state, params["edits"])
        save_state(state)
        installer_pid = os.environ.get("STUB_INTERRUPT_INSTALLER")
        write_count = sum(call["method"] == "config/batchWrite" for call in state["calls"])
        target = os.environ.get("STUB_INTERRUPT_WRITE")
        if (installer_pid == str(os.getppid()) and os.environ.get("STUB_INTERRUPT_HOME", home) == home
                and (target is None or write_count == int(target))):
            os.kill(int(installer_pid), signal.SIGKILL)
            raise SystemExit(0)
        result = {}
    else:
        print(json.dumps({"id": request["id"], "error": {
            "code": -32601, "message": "unknown method: " + str(method)
        }}), flush=True)
        continue
    print(json.dumps({"id": request["id"], "result": result}), flush=True)
'''

RECOVERY_STUB = STUB.replace(
    '        result = read_config(state, params)',
    '''        if os.environ.get("STUB_FAILED_READ") == home:
            print(json.dumps({"id": request["id"], "error": {
                "code": -32602, "message": "fixture config read failed"
            }}), flush=True)
            continue
        result = read_config(state, params)''',
).replace(
    '        write_trust(state, params["edits"])',
    '''        if os.environ.get("STUB_UNSAVED_WRITE") != home:
            write_trust(state, params["edits"])
        if os.environ.get("STUB_COVERAGE_HOME") == home:
            state["trust"][os.environ["STUB_COVERAGE_KEY"]] = "added after planning"''',
)


# Start a new interpreter in the fixture environment. Only its children execute the registered scripts.
HOOK_SERVER = """
import os, runpy, socket, subprocess, sys, tempfile
from pathlib import Path
from scripts.lib.fork_command_test_support import serve_commands
from scripts.lib.fork_test_support import forked_main

if "DOCUMENT_JOB" in os.environ:
    from scripts.astra import astra_work
    from scripts.hooks import berth_edit_check, hook_dispatch
elif "STAFF_FILE" in os.environ:
    from scripts.agents import pane_record, worker_lifecycle
    from scripts.hooks import conversation_pause, direct_run, staff_session_identity
    from scripts.message import review_hold, sessions
    from scripts.production import showrunners, staff
else:
    from scripts.hooks import checkpoint_gate, git_guard, transcript_guard


def run(argv, folder, environment, timeout):
    payload = argv.pop()
    # Restore the launcher's environment after Python startup and remove the fixture interpreter.
    for key in ("CLAUDE_PYTHON", "PYTHONPATH", "_", "SHLVL"):
        if key in os.environ:
            environment[key] = os.environ[key]
        else:
            environment.pop(key, None)

    def main():
        if not os.environ.get("PYTHONSAFEPATH"):
            sys.path.insert(0, str(Path(argv[0]).resolve().parent))
        with tempfile.TemporaryFile() as source:
            source.write(payload.encode())
            source.seek(0)
            os.dup2(source.fileno(), 0)
        sys.stdin = sys.__stdin__ = open(0, encoding="utf-8", closefd=False)
        runpy.run_path(argv[0], run_name="__main__")

    result = forked_main(main, argv, environment, folder, timeout=timeout)
    # The reply separates its fields with NUL bytes.
    if "\\0" in result.stdout + result.stderr:
        return subprocess.CompletedProcess(argv, 125, "", "The hook output has a NUL byte.\\n")
    return result


with socket.socket(fileno=int(sys.argv[1])) as server:
    serve_commands(server, run)
"""


ROLE_HOOK_PAYLOADS: tuple[tuple[str, dict[str, object]], ...] = (
    ("codex_pre_tool_use", {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                            "tool_input": {"command": "git stash list"}}),
    ("codex_role_start", {"hook_event_name": "SessionStart", "source": "startup"}),
    ("codex_role_prompt", {"hook_event_name": "UserPromptSubmit", "prompt": "Continue."}),
    ("codex_stop", {"hook_event_name": "Stop", "turn_id": "turn",
                    "last_assistant_message": "decision: approve the checkpoint"}),
    ("codex_session_end", {"hook_event_name": "SessionEnd"}),
)


class CodexHookInstallerTests(unittest.TestCase):
    root: Path = Path()
    home: Path = Path()
    codex_home: Path = Path()
    hooks_file: Path = Path()
    state_file: Path = Path()
    environment: dict[str, str] = {}
    cold_commands: set[str] = set()
    hook_servers: dict[frozenset[tuple[str, str]], tuple[Path, socket.socket]] = {}

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cold_commands = set()
        self.hook_servers = {}
        self.home = self.root / "home"
        self.home.mkdir()
        self.codex_home = self.root / "codex-home"
        self.codex_home.mkdir()
        self.hooks_file = self.codex_home / "hooks.json"
        self.state_file = self.root / "stub-state.json"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        executable = bin_dir / "codex"
        _ = executable.write_text(STUB.replace("__PYTHON__", sys.executable))
        executable.chmod(0o755)
        state = self.root / "state"
        state.mkdir()
        _ = (state / "holds.json").write_text("[]", encoding="utf-8")
        self.environment = {
            **os.environ,
            "HOME": str(self.home),
            "CODEX_HOME": str(self.codex_home),
            "XDG_STATE_HOME": str(state),
            "FN_LENGTH_HOOK_STATE": str(self.root / "fn-state"),
            "STUB_STATE": str(self.state_file),
            "PATH": str(bin_dir),
            # The prompt steps start this command detached. A test home has no reader of its activity.
            "AUTO_SILENCE_COMMAND": "true",
        }
        copies_config = self.root / "fixture-config/copies.conf"
        copies_config.parent.mkdir()
        _ = (copies_config.parent / "transcript_guard.conf").write_text("# one of: on, off\nenabled=on\n")
        _ = copies_config.write_text(
            f"remote_registry={self.root / 'copy-mirrors'}\n"
            + "# range: 0.001..\ngit_timeout_seconds=30\n"
            + "# range: 0.001..\nguard_timeout_seconds=10\n"
            + "# whole: 1..\nguard_choice_limit=32\n"
            + "# whole: 1..\nmax_shell_work=131072\n"
            + "# whole: 1..\nmax_syntax_depth=32\n"
            + "allow.copies/copies.py=The fixture allows the copy command.\n", encoding="utf-8")
        write_holds_config(copies_config.parent)
        self.environment["CONF_DIR"] = str(copies_config.parent)
        _ = self.environment.pop("CODEX_BIN", None)
        _ = self.environment.pop("STUB_DISABLED", None)
        _ = self.environment.pop("STUB_DISABLED_COMMAND", None)
        _ = self.environment.pop("STUB_DISABLED_WORKSPACE", None)
        _ = self.environment.pop("STUB_REFUSE", None)

    def run_installer(self, action: str, cwd: Path | None = None, *,
                      private_home: Path | None = None) -> subprocess.CompletedProcess[str]:
        args = [action]
        if private_home is not None:
            args.extend(("--private-continuing-home", str(private_home)))
        if process_boundary_for_case(self):
            return subprocess.run(
                [sys.executable, str(INSTALLER), *args],
                capture_output=True, text=True, check=False,
                env=self.environment, cwd=cwd, timeout=TEST_HANG_GUARD_SECS,
            )
        return invoke_cli(codex_hooks, codex_hooks.main, args, self.environment,
                          cwd if cwd is not None else Path.cwd())

    def bash_policy_script(self) -> str:
        hook = next(hook for hook in codex_hooks.HOOKS if hook.name == "scratch-guard")
        return shlex.split(hook.command)[-1].replace("$HOME/.claude", str(INSTALLER.resolve().parents[2]))

    @staticmethod
    def bash_payload(command: str | list[str]) -> str:
        return json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": "/"})

    def run_bash_policy(self, command: str | list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(INSTALLER.parents[1] / "lib/py"), self.bash_policy_script()],
            input=self.bash_payload(command), env={**self.environment, "PATH": os.environ["PATH"]}, text=True,
            capture_output=True, timeout=TEST_HANG_GUARD_SECS, check=False)

    def run_bash_policies(self, commands: Sequence[str | list[str]]) -> list[subprocess.CompletedProcess[str]]:
        """Run the first command through the launcher and batch the policy checks."""
        first = self.run_bash_policy(commands[0])
        script = self.bash_policy_script()
        result = subprocess.run([str(INSTALLER.parents[1] / "lib/py"), "-c", POLICY_DRIVER, script],
            input=json.dumps([self.bash_payload(command) for command in commands[1:]]),
            env={**self.environment, "PATH": os.environ["PATH"]}, text=True,
            capture_output=True, timeout=TEST_HANG_GUARD_SECS, check=False)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        outcomes = cast(list[tuple[int, str, str]], json.loads(result.stdout))
        return [first, *(subprocess.CompletedProcess([script], code, stdout, stderr) for code, stdout, stderr in outcomes)]

    def test_registered_bash_policy_refuses_clones_and_allows_the_checkout_service(self) -> None:
        hook = next(hook for hook in codex_hooks.HOOKS if hook.name == "scratch-guard")
        self.assertEqual((hook.event, hook.matcher), ("PreToolUse", "Bash"))
        for command, expected in (("git clone source destination", 2),
                                  ("copies.py run --repo . --commit HEAD -- true", 0)):
            with self.subTest(command=command):
                result = self.run_bash_policy(command)
                self.assertEqual(result.returncode, expected, result.stderr)
                if expected:
                    self.assertIn("copies.py run", result.stderr)

    def test_registered_policy_distinguishes_literal_and_executable_substitutions(self) -> None:
        cases = shell_policy_cases()
        results = self.run_bash_policies([case.command for case in cases])
        for case, result in zip(cases, results, strict=True):
            with self.subTest(command=case.command):
                self.assertEqual(result.returncode, 2 if case.operation else 0, result.stderr)
                if case.operation:
                    self.assertTrue(result.stderr.startswith(case.operation + ":"), result.stderr)
                else:
                    self.assertEqual(result.stdout, "")

    def test_interpreter_vectors_and_unresolved_programs_reach_the_codex_policy(self) -> None:
        vectors = argv_policy_cases()
        for (command, operation), result in zip(vectors, self.run_bash_policies([case[0] for case in vectors]), strict=True):
            with self.subTest(command=command):
                self.assertEqual(result.returncode, 2 if operation else 0, result.stderr)
                self.assertEqual(result.stderr.split(":", 1)[0] if result.stderr else "", operation)
        unresolved = unresolved_policy_cases()
        for (command, reason), result in zip(unresolved, self.run_bash_policies([case[0] for case in unresolved]), strict=True):
            with self.subTest(command=command):
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertTrue(result.stderr.startswith("unresolved relevant operation: " + reason + ":"), result.stderr)

    def test_recorded_commands_and_interpreter_descriptor_context_matrix(self) -> None:
        cases = repair_policy_cases()
        results = self.run_bash_policies([case.command for case in cases])
        for case, result in zip(cases, results, strict=True):
            with self.subTest(case=case.name, provenance=case.provenance):
                self.assertEqual(result.returncode, 2 if case.expected else 0, result.stderr)
                if case.expected:
                    self.assertTrue(result.stderr.startswith(case.expected + ":"), result.stderr)
                else:
                    self.assertNotIn("copies.py run", result.stderr)

    def state(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads(self.state_file.read_text()))

    def calls(self) -> list[dict[str, object]]:
        return cast(list[dict[str, object]], self.state()["calls"])

    def groups(self, event: str = "PostToolUse") -> list[dict[str, object]]:
        config = cast(dict[str, object], json.loads(self.hooks_file.read_text()))
        hooks = cast(dict[str, object], config["hooks"])
        return cast(list[dict[str, object]], hooks[event])

    def trust(self) -> dict[str, str]:
        return cast(dict[str, str], self.state()["trust"])

    def clear_calls(self) -> None:
        state = self.state()
        state["calls"] = []
        _ = self.state_file.write_text(json.dumps(state))

    def save_trust(self, trust: dict[str, str]) -> None:
        state = self.state()
        state["trust"] = trust
        _ = self.state_file.write_text(json.dumps(state))

    def listed_handlers(self) -> list[dict[str, object]]:
        with mock.patch.dict(os.environ, self.environment, clear=True):
            server = codex_hooks.AppServer(str(self.root / "bin/codex"), str(self.codex_home))
            try:
                _ = server.call("initialize", {})
                result = server.call("hooks/list", {"cwds": [str(self.home)]})
            finally:
                server.close()
        workspaces = cast(list[dict[str, object]], result["data"])
        return cast(list[dict[str, object]], workspaces[0]["hooks"])

    def add_retired_custom_group(self, command: str, event: str = "PostToolUse") -> None:
        config = cast(dict[str, object], json.loads(self.hooks_file.read_text()))
        hooks = cast(dict[str, list[dict[str, object]]], config["hooks"])
        hooks[event].append({"matcher": "apply_patch", "hooks": [
            {"type": "command", "command": RETIRED_COMMAND, "timeout": 99},
            {"type": "command", "command": command, "timeout": 20},
        ]})
        _ = self.hooks_file.write_text(json.dumps(config))

    def link_scripts(self) -> None:
        shared = self.home / ".claude"
        shared.mkdir(exist_ok=True)
        (shared / "scripts").symlink_to(INSTALLER.parents[2] / "scripts", target_is_directory=True)

    def role_registrations(self) -> dict[str, str]:
        """Read the registered command of each role hook, by its dispatcher event."""
        config = cast(dict[str, dict[str, list[dict[str, list[dict[str, str]]]]]], json.loads(self.hooks_file.read_text()))
        commands = [handler["command"] for groups in config["hooks"].values() for group in groups
                    for handler in group["hooks"] if "/hook_dispatch.py" in handler["command"]]
        registrations = {command.partition('hook_dispatch.py" ')[2].split()[0]: command for command in commands}
        self.assertEqual(len(registrations), len(commands), "A role hook is registered two times.")
        return registrations

    def prepare_private_hooks(self, *, claude: bool = False) -> None:
        self.link_scripts()
        _ = self.environment.pop("CODEX_HOME", None)
        _ = self.environment.pop("CLAUDE_CONFIG_DIR", None)
        installed = self.run_installer("install", private_home=self.codex_home)
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        if claude:
            home = self.root / "claude-home"
            home.mkdir()
            script = codex_hooks.PythonHookScript
            groups: tuple[tuple[str, dict[str, str], tuple[str, ...]], ...] = (
                ("PreToolUse", {"matcher": "Bash"}, ("fixture-check",)),
                ("SessionStart", {"matcher": "startup|resume|clear|compact"}, (
                    script("session-start-pane-record.py").command(),
                    script("session-start-direct-resume.py").command(),
                    script("showrunner-compaction.py").command(),
                )),
                ("PreCompact", {}, (script("pre-compact-marker.py", ("--family", "claude")).command(),)),
                ("Stop", {}, (script("hook_dispatch.py", ("stop",)).command(),
                              script("stop-direct-continue.py").command())),
                ("UserPromptSubmit", {}, (script("user-prompt-submit-conversation-pause.py").command(),)),
            )
            settings = {"hooks": {event: [{**matcher, "hooks": [
                {"type": "command", "command": command} for command in commands
            ]}] for event, matcher, commands in groups}}
            _ = (home / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
            installed = self.run_installer("install-claude", private_home=home)
            self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)

    def private_registration(self, event: str, suffix: str, *, family: str = "codex",
                             matcher: str | None = "*") -> str:
        groups = self.groups(event) if family == "codex" else self.private_claude_groups(event)
        (command,) = (
            str(handler["command"]) for group in groups if group.get("matcher") == matcher
            for handler in cast(list[dict[str, object]], group["hooks"])
            if str(handler.get("command", "")).endswith(suffix)
        )
        return command

    def private_claude_groups(self, event: str) -> list[dict[str, object]]:
        settings = self.root / "claude-home/settings.json"
        document = cast(dict[str, object], json.loads(settings.read_text(encoding="utf-8")))
        return cast(dict[str, list[dict[str, object]]], document["hooks"])[event]

    def hook_server(self, environment: dict[str, str]) -> tuple[Path, socket.socket]:
        # Imports can retain the home, config and staff paths. Share them only within one environment.
        key = frozenset(environment.items())
        if key not in self.hook_servers:
            server, client = socket.socketpair()
            self.addCleanup(client.close)
            with server:
                launcher = INSTALLER.parents[1] / "lib/py"
                _ = self.enterContext(process_supervisor.launch(
                    [str(launcher), "-c", HOOK_SERVER, str(server.fileno())], cwd=self.root, env=environment,
                    stdin=subprocess.DEVNULL, pass_fds=(server.fileno(),)))
            fd = client.fileno()
            interpreter = self.root / f"hook-python-{fd}"
            _ = interpreter.write_text(f"""#!/bin/bash
set -eu
# Let the real interpreter answer the version check from lib/py.
if [[ "$1" == -I ]]; then exec {shlex.quote(sys.executable)} "$@"; fi
IFS= read -r -d '' payload || :
set -- "$@" "$payload"
{shell_request(fd)}""")
            interpreter.chmod(0o700)
            self.hook_servers[key] = interpreter, client
        return self.hook_servers[key]

    def replay_hook(self, command: str, payload: Mapping[str, object], *,
                    environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = {**self.environment, "PATH": os.environ["PATH"],
               "CONVERSATION_PAUSE_STATE_DIR": str(self.root / "pause"),
               "XDG_STATE_HOME": str(self.root / "state"), **(environment or {})}
        descriptors: tuple[int, ...] = ()
        if command in self.cold_commands and "/lib/py" in command:
            interpreter, client = self.hook_server(env)
            env["CLAUDE_PYTHON"] = str(interpreter)
            descriptors = (client.fileno(),)
        try:
            result = subprocess.run(["sh", "-c", command], cwd=self.root, capture_output=True, text=True,
                                    env=env, pass_fds=descriptors, input=json.dumps(dict(payload)),
                                    timeout=TEST_HANG_GUARD_SECS, check=False)
        except subprocess.TimeoutExpired:
            # A late reply must not answer the next request.
            for _, server in self.hook_servers.values():
                server.close()
            self.hook_servers.clear()
            raise
        self.cold_commands.add(command)
        return result

    @process_boundary
    def test_private_installer_refuses_live_account_homes(self) -> None:
        selected_claude = self.root / "custom-claude"
        login_home = self.root / "login"
        login_home.mkdir()
        self.environment["CLAUDE_CONFIG_DIR"] = str(selected_claude)
        audit_home_reads = """
import pwd
import sys
from pathlib import Path
from types import SimpleNamespace
from scripts.hooks import codex_hooks

root = Path(sys.argv.pop(1))
login_home = sys.argv.pop(1)
pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=login_home)
def require_fixture_paths(event, arguments):
    if event in ('os.listdir', 'os.scandir', 'os.readlink', 'pathlib.Path.glob'):
        path = Path(arguments[0])
        if not path.is_relative_to(root) and not (event == 'os.readlink' and path in root.parents):
            raise AssertionError(f'live home access: {event} {path}')

sys.addaudithook(require_fixture_paths)
raise SystemExit(codex_hooks.main())
"""
        for action, home in (
            ("install", self.home / ".codex"),
            ("install", self.home / ".codex42"),
            ("install", self.codex_home),
            ("install-claude", self.home / ".claude"),
            ("install-claude", self.home / ".claude42"),
            ("install-claude", selected_claude),
            ("install", login_home / ".codex"),
            ("install", login_home / ".codex42"),
            ("install-claude", login_home / ".claude"),
        ):
            with self.subTest(action=action, home=home):
                home.mkdir(exist_ok=True)
                settings = home / ("hooks.json" if action == "install" else "settings.json")
                original = b'{"hooks": {}}\n'
                _ = settings.write_bytes(original)
                alias = self.root / f"alternate-{action}-{home.parent.name}-{home.name}"
                alias.symlink_to(home, target_is_directory=True)
                for destination in (home, alias):
                    result = subprocess.run(
                        [sys.executable, "-c", audit_home_reads, str(self.root.resolve()), str(login_home),
                         action, "--private-continuing-home", str(destination)],
                        env=self.environment, capture_output=True, text=True, check=False,
                        timeout=TEST_HANG_GUARD_SECS,
                    )
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("cannot use a live account home", result.stderr)
                    self.assertEqual(settings.read_bytes(), original)

    def test_continuing_private_homes_keep_tools_after_install(self) -> None:
        shared = self.home / ".claude"
        shared.mkdir()
        (shared / "scripts").symlink_to(INSTALLER.parents[2] / "scripts", target_is_directory=True)
        _ = self.environment.pop("CODEX_HOME", None)
        _ = self.environment.pop("CLAUDE_CONFIG_DIR", None)
        shared_settings = shared / "settings.json"
        _ = shared_settings.write_text('{"hooks": {}}\n', encoding="utf-8")
        instructions = (shared / "CLAUDE.md", self.home / ".codex/AGENTS.md")
        for path in instructions:
            path.parent.mkdir(exist_ok=True)
            _ = path.write_text("# Shared instructions\n", encoding="utf-8")
        claude_home = self.root / "claude-home"
        claude_home.mkdir()
        tool = "printf 'Write check ran\n'"
        initial = {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [
            {"type": "command", "command": tool, "timeout": 1},
        ]}]}}
        for family, action, home, path in (
            ("codex", "install", self.codex_home, self.hooks_file),
            ("claude", "install-claude", claude_home, claude_home / "settings.json"),
        ):
            with self.subTest(family=family):
                path.parent.mkdir(exist_ok=True)
                _ = path.write_text(json.dumps(initial))
                fresh = self.run_installer(action, private_home=home)
                self.assertEqual(fresh.returncode, 0, fresh.stdout + fresh.stderr)
                self.assertNotIn(f"role-tool {family}", path.read_text())

                command = self.private_registration("PreToolUse", tool, family=family)
                selected_home = "CODEX_HOME" if family == "codex" else "CLAUDE_CONFIG_DIR"
                result = self.replay_hook(command, {"hook_event_name": "PreToolUse", "tool_name": "Write"},
                                          environment={selected_home: str(home)})
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "Write check ran\n", ""))
        settings = shared_settings.read_text(encoding="utf-8")
        self.assertNotIn("role-tool claude", settings)
        self.assertNotIn("--restore-role", settings)
        self.assertEqual(settings, '{"hooks": {}}\n')
        for path in instructions:
            shared_instructions = path.read_text(encoding="utf-8")
            self.assertNotIn("## Staff assignments", shared_instructions)
            self.assertEqual(shared_instructions, "# Shared instructions\n")

    def test_registered_document_job_tools_enforce_named_edits_for_both_clients(self) -> None:
        checkout = self.root.resolve() / "checkout"
        checkout.mkdir()
        plan = checkout / "plan.md"
        _ = plan.write_text("# Plan\n")
        outside = self.root / "private.md"
        _ = outside.write_text("Private marker.\n")
        linked = checkout / "linked.md"
        linked.symlink_to(outside)
        caller = f"i1716-{uuid4().hex[:8]}-caller"
        shared = self.home / ".claude"
        shared.mkdir()
        (shared / "scripts").symlink_to(INSTALLER.parents[1], target_is_directory=True)
        families: tuple[staff.NativeFamily, ...] = ("claude", "codex")
        for family in families:
            folder = self.root / f"settings-{family}"
            folder.mkdir()
            if family == "claude":
                settings = codex_hooks.document_job_hooks(folder, self.codex_home, checkout, family)
                config = cast(dict[str, dict[str, list[dict[str, object]]]], json.loads(settings.read_text()))
                handlers = cast(list[dict[str, str]], config["hooks"]["PreToolUse"][0]["hooks"])
                command = handlers[0]["command"]
                self.assertTrue(command.endswith("job-tool claude"))
                self.assertEqual(settings.parent, folder)
            else:
                command = BERTH_COMMAND
            for role in ("designer", "reviewer"):
                folder = self.root / f"{family}-{role}-job"
                brief = astra_work.DocumentBrief(caller, f"{family}-{role}", role, "", str(checkout),
                    "Read the plan.", (astra_work.job_revision(checkout, plan.name),), (str(plan), str(linked)))
                _ = astra_work.reserve_document_job(folder, brief, astra_work.JobProfile(family, "fixture", "high", "", "fixture"))
                environment = {member_launch.DOCUMENT_JOB_ENV: str(folder)}
                cases: list[tuple[str, dict[str, object], bool]] = [
                    ("Read", {"file_path": str(plan)}, True),
                    ("Read", {"file_path": str(linked)}, False),
                    ("Bash", {"command": "printf change > plan.md"}, False),
                ]
                if family == "claude":
                    cases.extend([
                        ("Edit", {"file_path": str(plan)}, role == "designer"),
                        ("Write", {"file_path": str(linked)}, False),
                        ("Write", {"file_path": str(checkout / "other.md")}, False),
                    ])
                else:
                    for name, allowed in ((plan.name, role == "designer"), (linked.name, False), ("other.md", False)):
                        cases.append(("apply_patch", {"command": f"*** Begin Patch\n*** Update File: {name}\n@@\n-# Plan\n+# Revised\n*** End Patch"}, allowed))
                    cases.append(("apply_patch", {"command": "*** Begin Patch\n*** Update File: plan.md\n*** Move to: other.md\n@@\n-# Plan\n+# Revised\n*** End Patch"}, False))
                for tool, inputs, allowed in cases:
                    with self.subTest(family=family, role=role, tool=tool, inputs=inputs):
                        result = self.replay_hook(command, {"hook_event_name": "PreToolUse", "tool_name": tool,
                            "tool_input": inputs, "cwd": str(checkout)}, environment=environment)
                        self.assertEqual((result.returncode, result.stderr), (0, ""))
                        if allowed:
                            self.assertEqual(result.stdout, "")
                        else:
                            decision = cast(dict[str, dict[str, str]], json.loads(result.stdout))["hookSpecificOutput"]
                            self.assertEqual(decision["permissionDecision"], "deny")
                            self.assertTrue(decision["permissionDecisionReason"])
        self.assertEqual(plan.read_text(), "# Plan\n")
        self.assertEqual(outside.read_text(), "Private marker.\n")

    def test_registered_session_start_restores_the_staff_role(self) -> None:
        from scripts.agents import remote
        from scripts.direct import pass_record
        from scripts.lib.test_models_registry import write_registry

        self.prepare_private_hooks(claude=True)
        configuration = Path(self.environment["CONF_DIR"])
        _ = (configuration / "compaction_marker.conf").write_text("# range: 0.001..\nretention_hours=24\n", encoding="utf-8")
        _ = (configuration / "staff.conf").write_text("producer_workspace=producers\n", encoding="utf-8")
        _ = (configuration / "build_folders.conf").write_text(
            f"roots.session={self.root / 'sessions'}\n", encoding="utf-8")
        models = write_registry(configuration / "models.conf", {"roles": {"producer": "codex:gpt-test:high"}})
        for family in ("claude", "codex"):
            names = ("producer", "showrunner", "unit", "worker")
            ids = {role: staff.native_id(fixture_runtime_id(f"{self.root.name}-{family}-{role}")) for role in names}
            sessions = {role: staff.native_id(fixture_runtime_id(f"session-{identity}")) for role, identity in ids.items()}
            run = self.root / family
            run.mkdir()
            assignment = pass_record.state_path(run)
            _ = assignment.write_text(json.dumps({"run_id": run.name, "history_file": str(run / "history.jsonl"),
                                                  "pass": {"impl": {"worker_id": ids["worker"]}}}))
            dispatch = run / "dispatches"
            dispatch.mkdir()
            (dispatch / ids["worker"]).symlink_to(assignment)
            doc = run / "production.md"
            _ = doc.write_text("# Private production\n")
            rows = {
                "producer": staff.StaffRow(ids["producer"], "producer", f"{run.name}-producer", staff.StaffRoot(),
                                          current_session=sessions["producer"]),
                "showrunner": staff.StaffRow(ids["showrunner"], "showrunner", f"{run.name}-showrunner", staff.StaffRoot(),
                                            current_session=sessions["showrunner"], doc=staff.LiveDoc(remote.local_machine(), doc)),
                "unit": staff.StaffRow(ids["unit"], "unit", f"{run.name}-unit", staff.ReportsTo(ids["showrunner"]),
                                      current_session=sessions["unit"], unit_type=staff.UnitDetails("style"),
                                      run=staff.OpenRun(run)),
                "worker": staff.StaffRow(ids["worker"], "worker", f"{run.name}-worker", staff.ReportsTo(ids["unit"]),
                                        current_session=sessions["worker"], role=staff.KnownWorkerRole("impl")),
            }
            staff_file = run / "staff.json"
            env = {
                **self.environment,
                "HERDR_ENV": "0",
                "MODELS_CONFIG_FILE": str(models),
                "MODELS_LAUNCH_CONFIGURATION": "",
                "PATH": os.environ["PATH"],
                "XDG_STATE_HOME": str(self.root / "state"),
                "AUTO_SILENCE_COMMAND": "true",
                "CONVERSATION_PAUSE_STATE_DIR": str(self.root / "pause"),
                "CONVERSATION_PAUSE_NOW_EPOCH": "120",
                "NOTIFIER_STATE_DIR": str(self.root / "notifier"),
            }

            def save_staff() -> None:
                _ = staff_file.write_text(json.dumps({"schema": 2, "rows": [row.to_json() for row in rows.values()]}))

            with isolated_staff_file(staff_file, env, message_root=self.root):
                save_staff()
                for role, expected in (
                    ("producer", ("commands/producer/produce.md",) * 3),
                    ("showrunner", ("commands/showrunner/produce.md", str(doc), str(doc))),
                    ("unit", ("commands/unit/style.md", str(run), "An active /unit:style run")),
                    ("worker", (str(assignment),) * 3),
                ):
                    row = rows[role]
                    if role == "worker":
                        rows["unit"] = replace(rows["unit"], paused=staff.Paused(
                            "2026-01-01T00:00:00Z", "fixture", "maintenance", keep_workers=True))
                        save_staff()
                    self.replay_staff_pane(family, row, env)
                    for event, context in zip(("startup", "resume", "compact"), expected, strict=True):
                        with self.subTest(family=family, role=role, event=event):
                            if event == "compact":
                                self.replay_staff_precompact(family, row.current_session, env)
                            result = self.replay_staff_start(family, row.current_session, event, env)
                            self.assertIn(context, result)
                    with self.subTest(family=family, role=role, event="prompt and Stop"):
                        self.replay_private_staff_prompt_and_stop(family, row, env)

                for event in ("startup", "resume", "compact"):
                    with self.subTest(family=family, role="held unit", event=event):
                        result = self.replay_staff_start(family, sessions["unit"], event, env)
                        self.assertIn("Hold at the prompt.", result)
                        self.assertNotIn("commands/unit/style.md", result)
                self.replay_held_director(family, rows["unit"], run, env)
                with mock.patch.dict(os.environ, env, clear=True):
                    saved = staff.local_by_current_session(sessions["unit"])
                self.assertIsNotNone(saved)
                assert saved is not None
                self.assertEqual(saved.paused, rows["unit"].paused)

                rows["showrunner"] = replace(rows["showrunner"], paused=rows["unit"].paused)
                save_staff()
                for event in ("resume", "compact"):
                    with self.subTest(family=family, role="held showrunner", event=event):
                        result = self.replay_staff_start(family, sessions["showrunner"], event, env)
                        self.assertIn("Hold at the prompt.", result)
                        self.assertNotIn(str(doc), result)


    def replay_staff_start(self, family: str, session: str, source: str, env: dict[str, str]) -> str:
        if family == "claude":
            restore = self.private_registration("SessionStart", "session-start-pane-record.py\" --restore-role",
                                                family=family, matcher="startup|resume|clear|compact")
            commands = [restore]
            if source in ("resume", "compact"):
                commands.append(self.private_registration("SessionStart", "showrunner-compaction.py\" --restore-role",
                                                          family=family, matcher="compact|resume"))
        else:
            commands = [self.private_registration("SessionStart", " codex_role_start")]
        contexts: list[str] = []
        for command in commands:
            result = self.replay_hook(command, {"hook_event_name": "SessionStart", "source": source,
                                                "session_id": session}, environment=env)
            self.assertEqual((result.returncode, result.stderr), (0, ""), result.stderr)
            if result.stdout:
                contexts.append(self.hook_context(result.stdout))
        return "\n".join(contexts)

    def replay_staff_pane(self, family: str, row: staff.StaffRow, env: dict[str, str]) -> None:
        from scripts.herdr import pane_launch
        from scripts.message import session_records
        from scripts.production import fake_unit_host

        claude = family == "claude"
        suffix = "session-start-pane-record.py\"" if claude else " codex_role_start"
        hook = self.private_registration("SessionStart", suffix, family=family,
                                         matcher="startup|resume|clear|compact" if claude else "*")
        session, pane = row.current_session, "w1:p1"
        system = {**env, **fake_unit_host.environment(self.root), "PATH": os.environ["PATH"], "HERDR_ENV": "1",
                  "HERDR_SESSION": "default", "HERDR_PANE_ID": pane, "XDG_CONFIG_HOME": "h",
                  "HERDR_PANE_RECORD_DIR": str(self.root / "panes" / row.name)}
        payload = json.dumps({"hook_event_name": "SessionStart", "source": "startup",
                              "session_id": session, "cwd": str(self.root)})
        shell = os.getpid()
        if claude:
            launcher = self.root / "bin/claude"
            if not launcher.is_symlink():
                launcher.symlink_to(sys.executable)
            driver = '''
import subprocess, sys
raise SystemExit(subprocess.run(["/bin/sh", "-c", "exec " + sys.argv[1]],
                                input=sys.stdin.read(), text=True, check=False).returncode)
'''
            with subprocess.Popen([str(launcher), "-c", driver, hook], env=system, cwd=self.root,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True) as process:
                owner = process.pid
                argv = [str(launcher), "-c", driver, hook]
                fake_unit_host.process(system, owner, shell, argv, {})
                info = {"shell_pid": shell, "foreground_process_group_id": owner,
                        "foreground_processes": [{"pid": owner, "argv": argv}]}

                class ForegroundReply(socketserver.StreamRequestHandler):
                    @override
                    def handle(self) -> None:
                        request = cast(dict[str, object], json.loads(self.rfile.readline()))
                        if request.get("method") == "pane.process_info" and request.get("params") == {"pane_id": pane}:
                            _ = self.wfile.write(json.dumps({"result": {"process_info": info}}).encode() + b"\n")

                address = Path("h/herdr/herdr.sock")
                (self.root / address.parent).mkdir(parents=True, exist_ok=True)
                with chdir(self.root):
                    server = socketserver.UnixStreamServer(str(address), ForegroundReply)
                with server:
                    server.timeout = TEST_HANG_GUARD_SECS
                    thread = Thread(target=server.handle_request, daemon=True)
                    thread.start()
                    try:
                        stdout, stderr = process.communicate(payload, timeout=TEST_HANG_GUARD_SECS)
                    finally:
                        if process.poll() is None:
                            process.kill()
                    self.assertEqual((process.returncode, stdout, stderr), (0, "", ""), stderr)
                (self.root / address).unlink()
        else:
            owner = os.getpid()
            argv = ["codex", "--no-daemon"]
            fake_unit_host.write(system, [fake_unit_host.HostedUnit("default", pane, {})])
            shell = fake_unit_host.FIRST_SHELL
            marks = {key: system[key] for key in ("HERDR_PANE_ID", "HERDR_SESSION")}
            marks["CODEX_HOME"] = str(self.codex_home)
            fake_unit_host.process(system, owner, shell, argv, marks, started="12345")
            info = {"shell_pid": shell, "foreground_process_group_id": owner,
                    "foreground_processes": [{"pid": owner, "argv": argv}]}
            _ = Path(system["FAKE_HERDR_RESPONSES"]).write_text(json.dumps({
                f"--session default pane process-info --pane {pane}": {
                    "code": 0, "stdout": json.dumps({"result": {"process_info": info}})},
                "--session default pane list": {"code": 0, "stdout": json.dumps({"result": {"panes": [
                    {"pane_id": pane, "agent_session": {"kind": "id", "value": session}}]}})},
            }))
            driver = '''
import os, sys
from scripts.production import fake_unit_host
fake_unit_host.process(os.environ, os.getpid(), os.getppid(), ["dispatcher"], {})
os.execl("/bin/sh", "sh", "-c", "exec " + sys.argv[1])
'''
            result = subprocess.run([str(INSTALLER.parents[1] / "lib/py"), "-c", driver, hook],
                                    input=payload, env=system, cwd=self.root, capture_output=True, text=True,
                                    timeout=TEST_HANG_GUARD_SECS, check=False)
            self.assertEqual((result.returncode, result.stderr), (0, ""), result.stderr)
            self.assertNotIn('"systemMessage"', result.stdout)
        entries = pane_launch.read_strict(Path(system["HERDR_PANE_RECORD_DIR"]) / "default.json")
        if pane not in entries and not claude:
            # The dispatcher combines client output and discards the observation diagnostic.
            command = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/hooks/session-start-pane-record.py"'
            observation = self.replay_hook(command, {**cast(dict[str, object], json.loads(payload)),
                                                     "native_family": "codex"}, environment=system)
            self.fail(f"{row.name}: no pane observation. {observation.stderr}")
        self.assertIn(pane, entries, row.name)
        entry = entries[pane]
        self.assertEqual(entry.get("staff_id"), row.id)
        if not claude:
            self.assertEqual((entry.get("pid"), entry.get("proc_start")), (owner, session_records.process_start(owner)))

    @staticmethod
    def hook_context(stdout: str) -> str:
        document = cast(dict[str, dict[str, str]], json.loads(stdout))
        return document["hookSpecificOutput"]["additionalContext"]

    def replay_staff_precompact(self, family: str, session: str, env: dict[str, str]) -> None:
        command = self.private_registration("PreCompact", f"--family {family}", family=family,
                                            matcher=None if family == "claude" else "*")
        result = self.replay_hook(command, {"hook_event_name": "PreCompact", "session_id": session}, environment=env)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        marker = self.home / ".local/state/compaction" / f"{session}.json"
        self.assertIn(f'"family": "{family}"', marker.read_text(encoding="utf-8"))

    def replay_private_staff_prompt_and_stop(self, family: str, row: staff.StaffRow, env: dict[str, str]) -> None:
        from scripts.hooks import pause_record

        session = row.current_session
        if family == "codex":
            clear = self.private_registration("UserPromptSubmit", CLEAR_TURN_COMMAND)
            cleared = self.replay_hook(clear, {"hook_event_name": "UserPromptSubmit", "session_id": session},
                                       environment=env)
            self.assertEqual((cleared.returncode, cleared.stdout, cleared.stderr), (0, "", ""))
        director = row.kind in ("showrunner", "unit")
        if director:
            with mock.patch.dict(os.environ, env, clear=True):
                pause_record.write_record(pause_record.PauseRecord(
                    session, (), pause_record.Asked(100, pause_record.QuestionRead(0))))
        result = self.replay_staff_prompt(family, session, "no" if director else "Continue the assignment.", env)
        if director:
            self.assertIn("Automatic updates stay off", result)
            with mock.patch.dict(os.environ, env, clear=True):
                saved = pause_record.lookup_record(session)
            self.assertIsInstance(saved, pause_record.PauseRecord)
            assert isinstance(saved, pause_record.PauseRecord)
            self.assertIsInstance(saved.phase, pause_record.KeptOff)
        else:
            self.assertNotIn("Hold at the prompt.", result)
        marker = self.home / ".local/state/compaction" / f"{session}.json"
        with self.assertRaises(FileNotFoundError):
            _ = marker.read_text(encoding="utf-8")

        with mock.patch.dict(os.environ, env, clear=True):
            pause_record.write_record(pause_record.PauseRecord(session, (), pause_record.Replying(100)))
        self.replay_staff_stop(family, row, "decision: approve the checkpoint", env)
        with mock.patch.dict(os.environ, env, clear=True):
            saved = pause_record.lookup_record(session)
        self.assertIsInstance(saved, pause_record.PauseRecord)
        assert isinstance(saved, pause_record.PauseRecord)
        self.assertEqual(saved.phase, pause_record.Quiet(100, 120))

    def replay_staff_prompt(self, family: str, session: str, prompt: str, env: dict[str, str]) -> str:
        claude = family == "claude"
        suffix = "user-prompt-submit-conversation-pause.py\"" if claude else " codex_role_prompt"
        command = self.private_registration("UserPromptSubmit", suffix, family=family, matcher=None if claude else "*")
        result = self.replay_hook(command, {"hook_event_name": "UserPromptSubmit", "session_id": session,
                                           "prompt": prompt}, environment=env)
        self.assertEqual((result.returncode, result.stderr), (0, ""), result.stderr)
        return result.stdout

    def replay_staff_stop(self, family: str, row: staff.StaffRow, message: str, env: dict[str, str]) -> None:
        claude = family == "claude"
        stop = self.private_registration("Stop", " stop" if claude else " codex_stop", family=family,
                                         matcher=None if claude else "*")
        commands = [stop]
        if claude:
            commands.append(self.private_registration("Stop", "stop-direct-continue.py\"", family=family, matcher=None))
        payload = {"hook_event_name": "Stop", "session_id": row.current_session,
                   "turn_id": message, "last_assistant_message": message}
        for command in commands:
            result = self.replay_hook(command, payload, environment=env)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""), result.stderr)

    def replay_held_director(self, family: str, row: staff.StaffRow, run: Path, env: dict[str, str]) -> None:
        wait = run / "turn_wait.json"
        saved = wait.read_bytes()
        self.assertIn(b"WaitingForUser", saved)
        self.assertIn(b"Approve the checkpoint", saved)
        self.replay_staff_stop(family, row, "decision: close the run", env)
        self.assertEqual(wait.read_bytes(), saved)
        self.assertIn("Hold at the prompt.", self.replay_staff_prompt(family, row.current_session, "Continue.", env))

    @process_boundary
    def test_private_codex_app_server_lists_trusted_and_enabled_role_hooks(self) -> None:
        binary = shutil.which("codex")
        if binary is None:
            self.skipTest("native Codex is required to check the private hook report")
        assert binary is not None
        self.environment["CODEX_BIN"] = binary
        self.environment["PATH"] = os.environ["PATH"]
        self.prepare_private_hooks()
        checked = self.run_installer("check", cwd=self.root, private_home=self.codex_home)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        for name in ("shell-checks", "role-start", "role-prompt", "role-stop", "role-end"):
            self.assertIn(f"{name} codex hook: trusted", checked.stdout.splitlines())

    def test_private_shell_check_denies_git_stash(self) -> None:
        self.prepare_private_hooks()
        hook = self.private_registration("PreToolUse", " codex_pre_tool_use", matcher="Bash")
        for command, denied in (
            ("git stash list", True),
            (["env", "GIT_OPTIONAL_LOCKS=0", "git", "-C", str(self.root), "stash", "list"], True),
            ("git stash '", True),
            ("echo 'git stash list'", False),
        ):
            with self.subTest(command=command):
                result = self.replay_hook(hook, {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                                  "cwd": str(self.root), "tool_input": {"command": command}})
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                if denied:
                    output = cast(dict[str, dict[str, str]], json.loads(result.stdout))["hookSpecificOutput"]
                    self.assertEqual(output.get("permissionDecision"), "deny")
                    self.assertIn("git stash", output.get("permissionDecisionReason", ""))
                else:
                    self.assertEqual(result.stdout, "")

    def test_live_install_lists_and_trusts_the_role_hooks(self) -> None:
        installed = self.run_installer("install")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        self.assertEqual(set(self.role_registrations()), {event for event, _ in ROLE_HOOK_PAYLOADS})
        checked = self.run_installer("check")
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        for name in ("shell-checks", "role-start", "role-prompt", "role-stop", "role-end"):
            self.assertIn(f"{name} codex hook: trusted", checked.stdout.splitlines())

    def test_private_install_replaces_the_live_role_hooks(self) -> None:
        installed = self.run_installer("install")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        live = self.role_registrations()
        self.prepare_private_hooks()
        private = self.role_registrations()
        self.assertEqual(set(private), set(live))
        for command in private.values():
            self.assertNotIn("directors", command)

    def role_hook_payload(self, event: str, session: str) -> dict[str, object]:
        return {"session_id": session, "cwd": str(self.root), **dict(ROLE_HOOK_PAYLOADS)[event]}

    def test_live_role_hooks_do_nothing_for_a_session_that_is_not_a_live_director(self) -> None:
        from scripts.hooks import hook_dispatch
        from scripts.hooks.test_stop_direct_continue import SESSION, director_stop_fixture

        self.link_scripts()
        installed = self.run_installer("install")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        _ = self.environment.pop("UNIT_TEAM_ROLE", None)
        commands = self.role_registrations()
        with director_stop_fixture() as fixture:
            environment = {**fixture.environment, "HOME": str(self.home), "HERDR_AGENT_PANE": "1",
                           "CONVERSATION_PAUSE_STATE_DIR": str(self.root / "pause")}
            director = staff.StaffRow(staff.StaffId(SESSION), "showrunner", "director", staff.StaffRoot(),
                                      current_session=staff.StaffId(SESSION), run=staff.OpenRun(fixture.run))
            receipt = hook_dispatch.codex_stop_directory(self.root / "pause/codex-stops", SESSION) / "receipt"
            receipt.parent.mkdir(parents=True)
            _ = receipt.write_text("earlier turn\n")

            def state() -> dict[Path, bytes]:
                return {path: path.read_bytes() for folder in (fixture.root, self.root / "pause", self.root / "state")
                        for path in folder.rglob("*") if path.is_file()}

            python = self.root / "recording-python"
            started = self.root / "python-started"
            _ = python.write_text(f"#!/bin/sh\n: > {shlex.quote(str(started))}\nexit 1\n")
            python.chmod(0o755)
            for session_kind, rows, extra in (
                ("worker launch", (director,), {"UNIT_TEAM_ROLE": "impl", "CLAUDE_PYTHON": str(python)}),
                ("no launch of ours", (director,), {"HERDR_AGENT_PANE": "", "CLAUDE_PYTHON": str(python)}),
                ("worker row", (replace(director, kind="worker", run=staff.NoRun(),
                                        role=staff.KnownWorkerRole("impl")),), {}),
                ("test unit", (replace(director, kind="test_unit", unit_type=staff.UnitDetails("direct")),), {}),
                ("test showrunner", (replace(director, kind="test_showrunner"),), {}),
                ("no staff row", (), {}),
            ):
                _ = fixture.staff_file.write_text(json.dumps({"schema": 2, "rows": [row.to_json() for row in rows]}))
                before = state()
                for event, _ in ROLE_HOOK_PAYLOADS:
                    if "CLAUDE_PYTHON" in extra:
                        # A warm command gets the Python of the hook server, not the recording one.
                        self.cold_commands.discard(commands[event])
                    with self.subTest(session=session_kind, event=event):
                        result = self.replay_hook(commands[event], self.role_hook_payload(event, SESSION),
                                                  environment={**environment, **extra})
                        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
                        self.assertEqual(state(), before)
            self.assertFalse(started.exists())

    def test_live_role_hooks_help_a_unit_and_a_showrunner(self) -> None:
        from scripts.hooks import hook_dispatch
        from scripts.hooks.test_stop_direct_continue import SESSION, director_stop_fixture

        self.link_scripts()
        installed = self.run_installer("install")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        _ = self.environment.pop("UNIT_TEAM_ROLE", None)
        commands = self.role_registrations()
        for kind, role_text in (("unit", "commands/unit/direct.md"), ("showrunner", "commands/showrunner/produce.md")):
            with director_stop_fixture() as fixture:
                environment = {**fixture.environment, "HOME": str(self.home), "HERDR_ENV": "0", "HERDR_AGENT_PANE": "1",
                               "CONVERSATION_PAUSE_STATE_DIR": str(self.root / "pause")}
                if kind == "unit":
                    fixture.set_unit_type("direct")
                results = {event: self.replay_hook(commands[event], self.role_hook_payload(event, SESSION),
                                                   environment=environment)
                           for event in ("codex_role_start", "codex_pre_tool_use", "codex_stop")}
                for event, result in results.items():
                    with self.subTest(kind=kind, event=event):
                        self.assertEqual((result.returncode, result.stderr), (0, ""))
                with self.subTest(kind=kind, help="role text"):
                    self.assertIn(role_text, self.hook_context(results["codex_role_start"].stdout))
                with self.subTest(kind=kind, help="git stash"):
                    output = cast(dict[str, dict[str, str]],
                                  json.loads(results["codex_pre_tool_use"].stdout))["hookSpecificOutput"]
                    self.assertEqual(output["permissionDecision"], "deny")
                    self.assertIn("git stash", output["permissionDecisionReason"])
                with self.subTest(kind=kind, help="wait record"):
                    self.assertIn("WaitingForUser", (fixture.run / "turn_wait.json").read_text())
                with self.subTest(kind=kind, help="session end"):
                    receipts = hook_dispatch.codex_stop_directory(self.root / "pause/codex-stops", SESSION)
                    self.assertTrue(receipts.is_dir())
                    ended = self.replay_hook(commands["codex_session_end"],
                                             self.role_hook_payload("codex_session_end", SESSION), environment=environment)
                    self.assertEqual((ended.returncode, ended.stdout, ended.stderr), (0, "", ""))
                    self.assertFalse(receipts.exists())

    def test_transcript_guard_denies_a_conversation_file_change_by_shell_or_patch(self) -> None:
        self.prepare_private_hooks()
        path = "~/.claude/projects/project/session.jsonl"
        for tool, command, denied in (
            ("Bash", f"rm -f {path}", True),
            ("Bash", ["bash", "-lc", f"echo x >> {path}"], True),
            ("Bash", f"cat {path}", False),
            ("apply_patch", f"*** Begin Patch\n*** Update File: {path}\n@@\n-a\n+b\n*** End Patch\n", True),
            ("apply_patch", "*** Begin Patch\n*** Add File: notes.md\n+a\n*** End Patch\n", False),
        ):
            hook = self.private_registration("PreToolUse", 'pre-tool-use-transcript-guard.py"', matcher=tool)
            with self.subTest(tool=tool, command=command):
                result = self.replay_hook(hook, {"hook_event_name": "PreToolUse", "tool_name": tool,
                                                  "cwd": str(self.root), "tool_input": {"command": command}})
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                if denied:
                    output = cast(dict[str, dict[str, str]], json.loads(result.stdout))["hookSpecificOutput"]
                    self.assertEqual(output.get("permissionDecision"), "deny")
                    self.assertIn("conversation file", output.get("permissionDecisionReason", ""))
                else:
                    self.assertEqual(result.stdout, "")

    def test_private_codex_start_records_a_fresh_panes_report(self) -> None:
        from scripts.herdr import pane_launch
        from scripts.message import session_records
        from scripts.production import fake_unit_host

        self.prepare_private_hooks()
        hook = self.private_registration("SessionStart", " codex_role_start")
        host, pane = "private-role", "w1:p1"
        owner, shell = os.getpid(), 998070
        launch = ["codex", "--no-daemon"]
        environment = {**fake_unit_host.environment(self.root), "HERDR_ENV": "1", "HERDR_SESSION": host,
                       "HERDR_PANE_ID": pane, "HERDR_PANE_RECORD_DIR": str(self.root / "panes")}
        fake_unit_host.process(environment, owner, shell, launch, {}, started="12345")
        responses = Path(environment["FAKE_HERDR_RESPONSES"])
        with isolated_staff_file(self.root / "staff.json", self.environment):
            _ = (self.root / "staff.json").write_text(json.dumps({"schema": 2, "rows": []}))
            # The dispatcher forks. Give its PID a parent in the private process tree.
            driver = """
import os, sys
from scripts.production import fake_unit_host
fake_unit_host.process(os.environ, os.getpid(), os.getppid(), ["dispatcher"], {})
os.execl("/bin/sh", "sh", "-c", "exec " + sys.argv[1])
"""
            for reported in (False, True):
                with self.subTest(reported=reported):
                    session = fixture_runtime_id(f"fresh-codex-pane-{reported}")
                    report = {"kind": "id", "value": session} if reported else {"kind": "pending"}
                    info = {"shell_pid": shell, "foreground_process_group_id": owner,
                            "foreground_processes": [{"pid": owner, "argv": launch}]}
                    _ = responses.write_text(json.dumps({
                        f"--session {host} pane process-info --pane {pane}": {
                            "code": 0, "stdout": json.dumps({"result": {"process_info": info}})},
                        f"--session {host} pane list": {"code": 0, "stdout": json.dumps(
                            {"result": {"panes": [{"pane_id": pane, "agent_session": report}]}})},
                    }))
                    result = subprocess.run(
                        [str(INSTALLER.parents[1] / "lib/py"), "-c", driver, hook],
                        input=json.dumps({"hook_event_name": "SessionStart", "source": "startup",
                                          "session_id": session, "cwd": str(self.root)}),
                        env={**self.environment, "PATH": os.environ["PATH"], **environment}, cwd=self.root,
                        capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, check=False,
                    )
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
                    entry = pane_launch.read_strict(Path(environment["HERDR_PANE_RECORD_DIR"]) / f"{host}.json")[pane]
                    self.assertEqual((entry.get("session_id"), entry.get("pid"), entry.get("proc_start")),
                                     (session, owner, session_records.process_start(owner)))

    def test_live_role_start_gives_the_staff_row_the_new_thread_of_its_pane(self) -> None:
        from scripts.herdr import pane_launch
        from scripts.hooks.test_stop_direct_continue import SESSION, director_stop_fixture
        from scripts.message import session_records
        from scripts.agents.remote import local_machine
        from scripts.production import fake_unit_host, staff

        self.link_scripts()
        installed = self.run_installer("install")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        _ = self.environment.pop("UNIT_TEAM_ROLE", None)
        hook = self.role_registrations()["codex_role_start"]
        host, pane, owner, shell = "live-role", "w1:p1", os.getpid(), 998070
        driver = """
import os, sys
from scripts.production import fake_unit_host
fake_unit_host.process(os.environ, os.getpid(), os.getppid(), ["dispatcher"], {})
os.execl("/bin/sh", "sh", "-c", sys.argv[1])
"""
        for source, mark in (("clear", {"STAFF_ID": SESSION}), ("startup", {})):
            with self.subTest(source=source, mark=mark), director_stop_fixture() as fixture:
                thread = fixture_runtime_id(f"new-thread-{source}")
                environment = {**self.environment, **fixture.environment, **fake_unit_host.environment(self.root),
                               "HOME": str(self.home), "PATH": os.environ["PATH"], "HERDR_ENV": "1",
                               "HERDR_SESSION": host, "HERDR_PANE_ID": pane, "HERDR_AGENT_PANE": "1", **mark,
                               "HERDR_PANE_RECORD_DIR": str(self.root / "panes"),
                               "CONVERSATION_PAUSE_STATE_DIR": str(self.root / "pause")}
                launch = ["codex", "--no-daemon"]
                fake_unit_host.process(environment, owner, shell, launch, {}, started="12345")
                info = {"shell_pid": shell, "foreground_process_group_id": owner,
                        "foreground_processes": [{"pid": owner, "argv": launch}]}
                _ = Path(environment["FAKE_HERDR_RESPONSES"]).write_text(json.dumps({
                    f"--session {host} pane process-info --pane {pane}": {
                        "code": 0, "stdout": json.dumps({"result": {"process_info": info}})},
                    f"--session {host} pane list": {"code": 0, "stdout": json.dumps({"result": {"panes": [
                        {"pane_id": pane, "agent_session": {"kind": "id", "value": thread}}]}})},
                }))
                staffed = cast(dict[str, list[dict[str, object]]], json.loads(fixture.staff_file.read_text()))
                staffed["rows"][0].update(staff.RecordedOwnership(1, "codex", local_machine()).to_json())
                _ = fixture.staff_file.write_text(json.dumps(staffed))
                panes = self.root / "panes" / f"{host}.json"
                panes.parent.mkdir(exist_ok=True)
                entry = pane_launch.launch(pane, SESSION, str(self.root), {}, launch, kind="codex")
                entry["pid"], entry["proc_start"] = owner, session_records.process_start(owner) or ""
                _ = panes.write_text(json.dumps({pane: entry}))
                result = subprocess.run(
                    [str(INSTALLER.parents[1] / "lib/py"), "-c", driver, hook],
                    input=json.dumps({"hook_event_name": "SessionStart", "source": source, "session_id": thread,
                                      "cwd": str(self.root)}),
                    env=environment, cwd=self.root, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
                    check=False)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                (row,) = cast(dict[str, list[dict[str, object]]], json.loads(fixture.staff_file.read_text()))["rows"]
                self.assertEqual((row["id"], row["current_session"]), (SESSION, thread))
                self.assertIn("commands/showrunner/produce.md", self.hook_context(result.stdout))
                self.assertEqual(pane_launch.read_strict(panes)[pane].get("pid"), owner)

    def test_private_codex_prompt_retry_keeps_the_scheduled_source(self) -> None:
        from scripts.hooks import pause_record
        from scripts.hooks.test_stop_direct_continue import SESSION, director_stop_fixture

        self.prepare_private_hooks()
        stop = self.private_registration("Stop", " codex_stop")
        prompt_hook = self.private_registration("UserPromptSubmit", " codex_role_prompt")
        with director_stop_fixture() as fixture:
            environment = {**fixture.environment, "HOME": str(self.home),
                           "CONVERSATION_PAUSE_STATE_DIR": str(self.root / "pause")}
            stop_result = self.replay_hook(stop, {"hook_event_name": "Stop", "session_id": SESSION,
                                                  "turn_id": "director-declares-wait",
                                                  "last_assistant_message": "decision: approve the checkpoint"},
                                           environment=environment)
            self.assertEqual((stop_result.returncode, stop_result.stdout, stop_result.stderr), (0, "", ""))
            wait = fixture.run / "turn_wait.json"
            original_wait = wait.read_bytes()
            scheduled = "Check the phase status."
            with mock.patch.dict(os.environ, environment, clear=True):
                pause_record.write_scheduled_task_prompts(
                    SESSION, (pause_record.ScheduledTaskPrompt("status-once", scheduled, False),))
            payload = {"hook_event_name": "UserPromptSubmit", "session_id": SESSION, "prompt": scheduled}
            state = fixture.run / "progress_history_state.json"
            original_state = state.read_bytes()
            _ = state.write_text("{")
            failed = self.replay_hook(prompt_hook, payload, environment=environment)
            self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
            _ = state.write_bytes(original_state)
            retry = self.replay_hook(prompt_hook, payload, environment=environment)
            self.assertEqual((retry.returncode, retry.stdout, retry.stderr), (0, "", ""))
            self.assertEqual(wait.read_bytes(), original_wait)
            with mock.patch.dict(os.environ, environment, clear=True):
                self.assertEqual(pause_record.read_scheduled_prompts(SESSION), ())

    def test_private_codex_stop_replay_preserves_the_users_answer(self) -> None:
        from scripts.hooks import pause_record
        from scripts.hooks.test_stop_direct_continue import SESSION, director_stop_fixture

        self.prepare_private_hooks()
        stop = self.private_registration("Stop", " codex_stop")
        prompt_hook = self.private_registration("UserPromptSubmit", " codex_role_prompt")
        with director_stop_fixture() as fixture:
            environment = {**fixture.environment, "HOME": str(self.home),
                           "CONVERSATION_PAUSE_STATE_DIR": str(self.root / "pause")}
            with mock.patch.dict(os.environ, environment, clear=True):
                pause_record.write_record(pause_record.PauseRecord(
                    SESSION, (), pause_record.Asked(1, pause_record.QuestionRead(0))))
            payload = {"hook_event_name": "Stop", "session_id": SESSION, "turn_id": "director-asked",
                       "transcript_path": str(fixture.transcript), "last_assistant_message": "Continue the phase.",
                       "session_crons": [{"id": "answer-once", "schedule": "* * * * *", "recurring": False,
                                          "prompt": "no"}]}
            first = self.replay_hook(stop, payload, environment=environment)
            self.assertEqual(first.returncode, 2, first.stdout + first.stderr)
            self.assertIn("run active", first.stderr)
            answer = {"hook_event_name": "UserPromptSubmit", "session_id": SESSION, "prompt": "no"}
            scheduled = self.replay_hook(prompt_hook, answer, environment=environment)
            self.assertEqual((scheduled.returncode, scheduled.stdout, scheduled.stderr), (0, "", ""))
            with mock.patch.dict(os.environ, environment, clear=True):
                self.assertEqual(pause_record.read_scheduled_prompts(SESSION), ())
            changed = self.replay_hook(stop, {**payload, "stop_hook_active": True,
                                              "last_assistant_message": "decision: approve the checkpoint"},
                                       environment=environment)
            self.assertEqual((changed.returncode, changed.stdout, changed.stderr), (0, "", ""))
            self.assertIn("WaitingForUser", (fixture.run / "turn_wait.json").read_text(encoding="utf-8"))
            replayed = self.replay_hook(stop, payload, environment=environment)
            self.assertEqual((replayed.returncode, replayed.stdout, replayed.stderr), (0, "", ""))
            response = self.replay_hook(prompt_hook, answer, environment=environment)
            self.assertEqual(response.returncode, 0, response.stderr)
            self.assertIn("Automatic updates stay off", response.stdout)
            with mock.patch.dict(os.environ, environment, clear=True):
                saved = pause_record.lookup_record(SESSION)
            self.assertIsInstance(saved, pause_record.PauseRecord)
            assert isinstance(saved, pause_record.PauseRecord)
            self.assertIsInstance(saved.phase, pause_record.KeptOff)

    def test_native_session_start_passes_the_proved_codex_generation(self) -> None:
        from scripts.agents import pane_record
        from scripts.message import session_records

        identity = staff.native_id(fixture_runtime_id("codex-start-hook"))
        row = staff.StaffRow(identity, "unit", "fixture", staff.StaffRoot(), current_session=identity,
                             exited=staff.Exited("2000-01-01T00:00:00+00:00", "operator", "fixture"))
        pid, generation = 200, "1234"
        payload = json.dumps({"session_id": identity, "hook_event_name": "SessionStart"})
        with (mock.patch.object(sys, "argv", [str(INSTALLER), "session-start"]),
              mock.patch.object(sys, "stdin", io.StringIO(payload)),
              mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,))),
              mock.patch.object(os, "getppid", return_value=pid),
              mock.patch.object(pane_record, "process_arguments", return_value=["codex"]),
              mock.patch.object(session_records, "process_start", return_value=generation),
              mock.patch.object(staff, "record_start") as record_start):
            self.assertEqual(codex_hooks.main(), 0)
        proof = staff.ProvedSessionStart(row.id, identity, staff.SessionProcessGeneration(pid, generation))
        record_start.assert_called_once_with(proof)

    @process_boundary
    def test_fresh_install_creates_group_and_records_trust(self) -> None:
        result = self.run_installer("install")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.groups(), [
            {"matcher": "apply_patch", "hooks": [FN_HANDLER]},
            QUEUE_GROUP,
            BERTH_SHELL_GROUP,
            WATCH_GROUP,
        ])
        self.assertTrue(self.hooks_file.read_text().endswith("\n"))
        self.assertIn('\n  "hooks":', self.hooks_file.read_text())
        calls = self.calls()
        self.assertEqual([call["method"] for call in calls],
                         ["initialize", "hooks/list"] + ["config/batchWrite", "hooks/list"] * len(codex_hooks.HOOKS))
        initialize = cast(dict[str, object], calls[0]["params"])
        client = cast(dict[str, object], initialize["clientInfo"])
        capabilities = cast(dict[str, object], initialize["capabilities"])
        self.assertEqual(client["name"], "codex_hooks")
        self.assertEqual(capabilities["experimentalApi"], True)
        self.assertEqual(calls[1]["params"], {"cwds": [str(self.home)]})
        write = cast(dict[str, object], calls[2]["params"])
        self.assertEqual(write["reloadUserConfig"], True)
        edits = cast(list[dict[str, object]], write["edits"])
        self.assertEqual(len(edits), 1)
        self.assertEqual(edits[0]["keyPath"], "hooks.state")
        self.assertEqual(edits[0]["mergeStrategy"], "upsert")
        self.assertEqual(self.groups("PreToolUse"), PRE_GROUPS)
        trust = self.trust()
        self.assertEqual(len(trust), len(codex_hooks.HOOKS))
        self.assertIn("fn-length codex hook: trusted " + next(iter(trust)), result.stdout)
        self.assertIn(f"berth codex hook: trusted {self.hooks_file}:pre_tool_use:0:0", result.stdout)
        self.assertIn(f"scratch-guard codex hook: trusted {self.hooks_file}:pre_tool_use:1:0", result.stdout)
        self.assertIn(f"build-hold-guard codex hook: trusted {self.hooks_file}:pre_tool_use:2:0", result.stdout)
        self.assertIn(f"self-edit-watch codex hook: trusted {self.hooks_file}:post_tool_use:3:0", result.stdout)
        self.assertEqual(self.groups("SessionStart"), LIFECYCLE_GROUPS["SessionStart"])
        self.assertEqual(self.groups("SubagentStart"), [STE_GROUP])
        self.assertEqual(self.groups("PreCompact"), [COMPACTION_GROUP])
        self.assertIn(f"compaction-marker codex hook: trusted {self.hooks_file}:pre_compact:0:0", result.stdout)
        for event, listed_event, names, key, matcher in (
            ("UserPromptSubmit", "userPromptSubmit", ("compaction-clear-turn", "role-prompt"), "user_prompt_submit", None),
            ("PostCompact", "postCompact", ("compaction-clear-end",), "post_compact", "*"),
            ("Stop", "stop", ("turn-end", "role-stop"), "stop", None),
            ("SessionEnd", "sessionEnd", ("role-end",), "session_end", "*"),
        ):
            self.assertEqual(self.groups(event), LIFECYCLE_GROUPS[event])
            for index, name in enumerate(names):
                self.assertIn(f"{name} codex hook: trusted {self.hooks_file}:{key}:{index}:0", result.stdout)
            listed = [entry for entry in self.listed_handlers() if entry["eventName"] == listed_event]
            self.assertEqual([(entry["matcher"], entry["trustStatus"], entry["enabled"]) for entry in listed],
                             [(matcher, "trusted", True)] * len(names))
        self.assertIn(f"ste codex hook: trusted {self.hooks_file}:session_start:0:0", result.stdout)
        self.assertIn(f"staff-start codex hook: trusted {self.hooks_file}:session_start:2:0", result.stdout)
        self.assertIn(f"role-start codex hook: trusted {self.hooks_file}:session_start:3:0", result.stdout)
        self.assertIn(f"shell-checks codex hook: trusted {self.hooks_file}:pre_tool_use:5:0", result.stdout)
        self.assertIn(f"ste-subagent codex hook: trusted {self.hooks_file}:subagent_start:0:0", result.stdout)
        self.assertEqual(self.state()["cwd"], str(self.home))
        self.assertEqual(self.state()["argv"], ["app-server"])

        checked = self.run_installer("check")
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)

    def test_existing_mac_groups_keep_their_indexes(self) -> None:
        old_groups = [
            {"matcher": "Edit|Write", "hooks": [{"type": "command", "command": "random-ack", "timeout": 5}]},
            {"matcher": "apply_patch", "hooks": [{"type": "command", "command": "basedpyright", "timeout": 20}]},
        ]
        _ = self.hooks_file.write_text(json.dumps({"hooks": {"PostToolUse": old_groups}}))
        result = self.run_installer("install")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.groups()[:2], old_groups)
        self.assertEqual(self.groups()[2:], [
            {"matcher": "apply_patch", "hooks": [FN_HANDLER]},
            QUEUE_GROUP,
            BERTH_SHELL_GROUP,
            WATCH_GROUP,
        ])
        self.assertEqual(len(self.groups()), len(old_groups) + POST_TOOL_GROUP_COUNT)

    def test_install_replaces_old_prompt_commands_and_keeps_custom_trust(self) -> None:
        custom = {"type": "command", "command": "custom-prompt", "timeout": 10}
        old = [
            {"type": "command", "command": '"$HOME/.claude/scripts/hooks/compaction-marker-clear.sh"',
             "timeout": 10},
            {"type": "command", "command": GOAL_CARD_COMMAND, "timeout": 10},
            {"type": "command", "command": GOAL_CARD_COMMAND + " 2>/dev/null || true", "timeout": 10},
            {"type": "command", "command": DIRECTOR_HOLD_COMMAND, "timeout": 10},
        ]
        group: dict[str, object] = {"matcher": "*", "hooks": [*old, custom]}
        _ = self.hooks_file.write_text(json.dumps({"hooks": {"UserPromptSubmit": [group]}}), encoding="utf-8")
        before = next(entry for entry in self.listed_handlers() if entry["command"] == "custom-prompt")
        self.save_trust({cast(str, before["key"]): cast(str, before["currentHash"])})

        result = self.run_installer("install")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.groups("UserPromptSubmit"), [{**group, "hooks": [custom]}, *LIFECYCLE_GROUPS["UserPromptSubmit"]])
        entries = [entry for entry in self.listed_handlers() if entry["eventName"] == "userPromptSubmit"]
        self.assertEqual([(entry["command"], entry["trustStatus"]) for entry in entries],
                         [("custom-prompt", "trusted"), (CLEAR_TURN_COMMAND, "trusted"),
                          (codex_hooks.LIVE_ROLE_HOOKS[2].command, "trusted")])

        again = self.run_installer("install")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(self.groups("UserPromptSubmit"), [{**group, "hooks": [custom]}, *LIFECYCLE_GROUPS["UserPromptSubmit"]])

    def test_install_keeps_the_hooks_link_and_adds_missing_hooks_to_its_target(self) -> None:
        shared = self.root / "shared"
        shared.mkdir()
        target = shared / "hooks.json"
        existing = {"matcher": "apply_patch", "hooks": [FN_HANDLER]}
        _ = target.write_text(json.dumps({"hooks": {"PostToolUse": [existing]}}))
        self.hooks_file.symlink_to(Path("..") / "shared" / "hooks.json")
        original_link = os.readlink(self.hooks_file)

        result = self.run_installer("install")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.hooks_file.is_symlink())
        self.assertEqual(os.readlink(self.hooks_file), original_link)
        self.assertEqual(self.hooks_file.resolve(), target)
        self.assertEqual(self.groups(), [existing, QUEUE_GROUP, BERTH_SHELL_GROUP, WATCH_GROUP])
        self.assertEqual(target.read_bytes(), self.hooks_file.read_bytes())
        self.assertEqual(len(self.trust()), len(codex_hooks.HOOKS))
        self.assertEqual({entry.name for entry in shared.iterdir()}, {"hooks.json"})

    def test_install_creates_the_temporary_hooks_file_beside_the_link_target(self) -> None:
        target = self.root / "shared" / "hooks.json"
        self.hooks_file.symlink_to(target)
        output = io.StringIO()
        with (
            mock.patch.dict(os.environ, self.environment, clear=True),
            mock.patch.object(sys, "argv", ["codex_hooks.py", "install"]),
            mock.patch.object(tempfile, "mkstemp", wraps=tempfile.mkstemp) as create,
            redirect_stdout(output),
        ):
            result = codex_hooks.main()
        self.assertEqual(result, 0, output.getvalue())
        create.assert_called_once_with(prefix=".hooks-", suffix=".json", dir=str(target.parent.resolve()))
        self.assertTrue(self.hooks_file.is_symlink())
        self.assertEqual(self.groups(), [
            {"matcher": "apply_patch", "hooks": [FN_HANDLER]},
            QUEUE_GROUP,
            BERTH_SHELL_GROUP,
            WATCH_GROUP,
        ])

    def _assert_existing_fn_group_keeps_trust(self, old_groups: list[dict[str, object]]) -> None:
        fn_group = {"matcher": "apply_patch", "hooks": [FN_HANDLER]}
        original = [*old_groups, fn_group]
        _ = self.hooks_file.write_text(json.dumps({"hooks": {"PostToolUse": original}}))
        seeded = self.run_installer("install")
        self.assertEqual(seeded.returncode, 0, seeded.stdout + seeded.stderr)
        fn_key = next(key for key in self.trust() if key.endswith(f":{len(old_groups)}:0"))
        fn_hash = self.trust()[fn_key]
        _ = self.hooks_file.write_text(json.dumps({"hooks": {"PostToolUse": original}}))
        self.save_trust({fn_key: fn_hash})
        self.clear_calls()

        result = self.run_installer("install")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.groups(), [*original, QUEUE_GROUP, BERTH_SHELL_GROUP, WATCH_GROUP])
        self.assertEqual(self.trust()[fn_key], fn_hash)
        writes = [call for call in self.calls() if call["method"] == "config/batchWrite"]
        written = [key for call in writes
                   for edit in cast(list[dict[str, object]], cast(dict[str, object], call["params"])["edits"])
                   for key in cast(dict[str, object], edit["value"])]
        self.assertEqual(written, [f"{self.hooks_file}:pre_tool_use:{index}:0" for index in range(len(PRE_GROUPS) - 1)] + [
            f"{self.hooks_file}:session_start:0:0", f"{self.hooks_file}:subagent_start:0:0",
            f"{self.hooks_file}:session_start:1:0", f"{self.hooks_file}:session_start:2:0",
            f"{self.hooks_file}:post_tool_use:{len(original)}:0",
            f"{self.hooks_file}:pre_compact:0:0", f"{self.hooks_file}:user_prompt_submit:0:0",
            f"{self.hooks_file}:post_compact:0:0",
            f"{self.hooks_file}:stop:0:0",
            f"{self.hooks_file}:post_tool_use:{len(original) + 1}:0",
            f"{self.hooks_file}:post_tool_use:{len(original) + 2}:0",
            f"{self.hooks_file}:pre_tool_use:{len(PRE_GROUPS) - 1}:0", f"{self.hooks_file}:session_start:3:0",
            f"{self.hooks_file}:user_prompt_submit:1:0", f"{self.hooks_file}:stop:1:0",
            f"{self.hooks_file}:session_end:0:0",
        ])
        self.assertEqual(len(self.trust()), len(codex_hooks.HOOKS))

    def test_existing_natedev_fn_group_keeps_trust(self) -> None:
        self._assert_existing_fn_group_keeps_trust([])

    def test_existing_mac_fn_group_keeps_trust(self) -> None:
        old_groups: list[dict[str, object]] = [
            {"matcher": "Edit|Write", "hooks": [{"type": "command", "command": "random-ack", "timeout": 5}]},
            {"matcher": "apply_patch", "hooks": [{"type": "command", "command": "basedpyright", "timeout": 20}]},
        ]
        self._assert_existing_fn_group_keeps_trust(old_groups)

    def test_second_install_is_idempotent_and_does_not_retrust(self) -> None:
        first = self.run_installer("install")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(self.groups("PreToolUse").count(HOLD_GROUP), 1)
        before = self.hooks_file.read_bytes()
        modified = self.hooks_file.stat().st_mtime_ns
        trust = self.trust()
        state = self.state()
        state["calls"] = []
        _ = self.state_file.write_text(json.dumps(state))
        second = self.run_installer("install")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual(self.hooks_file.read_bytes(), before)
        self.assertEqual(self.hooks_file.stat().st_mtime_ns, modified)
        self.assertEqual(self.groups("PreToolUse").count(HOLD_GROUP), 1)
        self.assertEqual(self.trust(), trust)
        self.assertEqual([call["method"] for call in self.calls()], ["initialize", "hooks/list"])
        checked = self.run_installer("check")
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertIn("build-hold-guard codex hook: trusted", checked.stdout.splitlines())
        hold = next(entry for entry in self.listed_handlers() if entry["command"] == HOLD_COMMAND)
        self.assertEqual((hold["eventName"], hold["matcher"], hold["trustStatus"], hold["enabled"]),
                         ("preToolUse", "Bash", "trusted", True))

    def test_cleanup_preserves_trusted_custom_handlers_at_new_keys(self) -> None:
        self.environment["PYTHONPYCACHEPREFIX"] = str(self.root / "bytecode")
        _ = self.environment.pop("PYTHONDONTWRITEBYTECODE", None)
        installed = self.run_installer("install")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        installed_registry = self.hooks_file.read_bytes()
        installed_trust = self.trust()
        self.add_retired_custom_group("custom-post")
        self.add_retired_custom_group("custom-pre", "PreToolUse")
        trusted = self.trust()
        custom_hashes: dict[str, str] = {}
        for entry in self.listed_handlers():
            command = entry["command"]
            if command in {"custom-post", "custom-pre"}:
                key = cast(str, entry["key"])
                current_hash = cast(str, entry["currentHash"])
                trusted[key] = current_hash
                custom_hashes[cast(str, command)] = current_hash
        self.save_trust(trusted)
        self.clear_calls()

        result = self.run_installer("install")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        writes = [call for call in self.calls() if call["method"] == "config/batchWrite"]
        self.assertEqual(len(writes), 2)
        expected = {
            f"{self.hooks_file}:post_tool_use:4:0": custom_hashes["custom-post"],
            f"{self.hooks_file}:pre_tool_use:{len(PRE_GROUPS)}:0": custom_hashes["custom-pre"],
        }
        cleaned = {key for key, value in trusted.items() if value in custom_hashes.values()}
        staged, final = (cast(dict[str, object], write["params"]) for write in writes)
        self.assertEqual(staged["reloadUserConfig"], True)
        self.assertEqual(final["reloadUserConfig"], True)
        expected_stage = {key: {"enabled": False} for key in expected.keys() | cleaned}
        expected_final = {**dict.fromkeys(cleaned), **{key: {"trusted_hash": value} for key, value in expected.items()}}
        for params, values in ((staged, expected_stage), (final, expected_final)):
            edits = cast(list[dict[str, object]], params["edits"])
            self.assertCountEqual(edits, [
                {"keyPath": f"hooks.state.{json.dumps(key)}", "value": value, "mergeStrategy": "replace"}
                for key, value in values.items()
            ])
        self.assertEqual(set(self.trust()) - set(trusted), set(expected))
        self.assertEqual(set(trusted) - self.trust().keys(), cleaned)
        for entry in self.listed_handlers():
            if entry["command"] in custom_hashes:
                self.assertEqual(entry["trustStatus"], "trusted")
                self.assertIn(entry["key"], expected)
        self.clear_calls()
        repeated = self.run_installer("install")
        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        self.assertEqual([call["method"] for call in self.calls()], ["initialize", "hooks/list"])

        with self.subTest(scenario="interrupted installation in shared homes"):
            _ = self.hooks_file.write_bytes(installed_registry)
            self.save_trust(installed_trust)
            self.assert_interrupted_install_migration()

    def assert_interrupted_install_migration(self) -> None:
        self.add_retired_custom_group("custom duplicate")
        self.add_retired_custom_group("custom control")
        initial = cast(dict[str, dict[str, list[dict[str, object]]]], json.loads(self.hooks_file.read_text()))
        group = cast(list[object], initial["hooks"]["PostToolUse"][4]["hooks"])
        group.append(group[-1])
        original_registry = json.dumps(initial)
        _ = self.hooks_file.write_text(original_registry)

        linked_home = self.home / ".codex2"
        linked_home.mkdir()
        (linked_home / "hooks.json").symlink_to(self.hooks_file)
        linked_state = self.root / "linked-state.json"
        self.environment["STUB_ACCOUNT_STATES"] = json.dumps({str(linked_home): str(linked_state)})
        journal = self.hooks_file.with_name(".codex-hooks-install.json")
        cases = ((self.codex_home, self.state_file, 1), (linked_home, linked_state, 2))
        initial_trust: dict[Path, dict[str, str]] = {}
        expected_active: dict[Path, dict[str, str | None]] = {}
        berth_hashes: dict[Path, str] = {}
        for home, state_file, trusted_duplicate in cases:
            with mock.patch.object(self, "codex_home", home):
                entries = {entry["key"]: cast(str, entry["currentHash"]) for entry in self.listed_handlers()}
            prefix = f"{home / 'hooks.json'}:post_tool_use"
            stale_slot, first, second = (f"{prefix}:4:{index}" for index in range(3))
            control = f"{prefix}:5:1"
            duplicate = (first, second)[trusted_duplicate - 1]
            berth_hashes[state_file] = entries[f"{home / 'hooks.json'}:pre_tool_use:0:0"]
            initial_trust[state_file] = {
                **(self.trust() if home == self.codex_home else {}),
                stale_slot: entries[stale_slot], duplicate: entries[duplicate], control: entries[control],
            }
            expected_active[state_file] = {
                stale_slot: entries[duplicate] if trusted_duplicate == 1 else None,
                first: entries[duplicate] if trusted_duplicate == 2 else None,
                f"{prefix}:5:0": entries[control],
            }

        retired = {"type": "command", "command": RETIRED_COMMAND, "timeout": 99}
        managed = {"type": "command", "command": BERTH_COMMAND, "timeout": 29.5}
        initial["hooks"]["PreToolUse"][0]["hooks"] = [retired, managed]
        handlers = cast(list[dict[str, object]], initial["hooks"]["PostToolUse"][5]["hooks"])
        handlers[1]["timeout"] = 20.5
        fractional_registry = json.dumps(initial)
        fractional_trust: dict[Path, dict[str, str]] = {}
        expected_fractional: dict[Path, dict[str, str | None]] = {}
        for home, state_file, _ in cases:
            prefix = f"{home / 'hooks.json'}:pre_tool_use:0"
            fractional_trust[state_file] = {**initial_trust[state_file], f"{prefix}:1": berth_hashes[state_file]}
            expected_fractional[state_file] = {**expected_active[state_file], f"{prefix}:0": berth_hashes[state_file]}

        unchanged_stages = ("after journal write", "after registry replacement", "after trust write",
                            "before journal removal")
        normalized_stages = ("after normalization journal", "after normalization replacement", "after migration journal",
                             "after final replacement", "after trust write", "before journal removal")
        for normalize, stop_points in ((False, unchanged_stages), (True, normalized_stages)):
            for stop_point in stop_points:
                with self.subTest(normalize=normalize, stop_point=stop_point):
                    journal.unlink(missing_ok=True)
                    starting_registry = fractional_registry if normalize else original_registry
                    _ = self.hooks_file.write_text(starting_registry)
                    starting_trust = fractional_trust if normalize else initial_trust
                    expected_trust = expected_fractional if normalize else expected_active
                    for _, state_file, _ in cases:
                        _ = state_file.write_text(json.dumps({"trust": starting_trust[state_file]}))
                    stopped = subprocess.run(
                        [sys.executable, "-c", INTERRUPTED_REMOVAL, stop_point,
                         str(journal), str(self.hooks_file), str(INSTALLER), "install"],
                        env=self.environment, text=True, capture_output=True, check=False,
                        cwd=INSTALLER.resolve().parents[2], timeout=TEST_HANG_GUARD_SECS,
                    )
                    self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stdout + stopped.stderr)
                    self.assertTrue(journal.read_bytes())
                    if stop_point == "after normalization journal":
                        self.assertEqual(self.hooks_file.read_text(), starting_registry)
                    if stop_point in {"after normalization replacement", "after migration journal"}:
                        self.assertEqual(self.groups("PreToolUse")[0]["hooks"], [retired, {**managed, "timeout": 30}])
                        self.assertEqual(self.groups()[5]["hooks"], [retired, {
                            "type": "command", "command": "custom control", "timeout": 21}])
                    if stop_point == "before journal removal":
                        self.assert_install_migration(expected_trust)
                    recovered = self.run_installer("install")
                    self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
                    self.assert_install_migration(expected_trust)
                    if normalize:
                        self.assertEqual(self.groups("PreToolUse")[0]["hooks"], [{**managed, "timeout": 30}])
                        for home, _, _ in cases:
                            with mock.patch.object(self, "codex_home", home):
                                entries = self.listed_handlers()
                            control = next(entry for entry in entries if entry["command"] == "custom control")
                            self.assertEqual((control["timeoutSec"], control["trustStatus"]), (21, "modified"))
                    with self.assertRaises(FileNotFoundError):
                        _ = journal.read_bytes()

        with self.subTest(scenario="refuse an RPC acknowledgment without saved trust"):
            _ = self.hooks_file.write_text(original_registry)
            for state_file, trust in initial_trust.items():
                _ = state_file.write_text(json.dumps({"trust": trust}))
            executable = self.root / "bin/codex"
            original_stub = executable.read_text()
            silent_stub = original_stub.replace('        write_trust(state, params["edits"])', "        pass")
            self.assertNotEqual(original_stub, silent_stub)
            _ = executable.write_text(silent_stub)
            try:
                refused = self.run_installer("install")
            finally:
                _ = executable.write_text(original_stub)
            self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
            self.assertIn("saved hook trust does not match the journal", refused.stderr)
            self.assertEqual(len(refused.stderr.splitlines()), 1)
            self.assertTrue(journal.read_bytes())
            recovered = self.run_installer("install")
            self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
            self.assert_install_migration(expected_active)
            with self.assertRaises(FileNotFoundError):
                _ = journal.read_bytes()

        self.assert_complete_disabled_migration(linked_home, journal)
        self.assert_staged_disabled_migration(linked_home)
        self.assert_late_alias_recovery()

    def assert_complete_disabled_migration(self, alias: Path, journal: Path) -> None:
        alias_config = alias / "config.toml"
        alias_config.symlink_to(self.codex_home / "config.toml")
        alias_registry = alias / "hooks.json"
        states = self.environment["STUB_ACCOUNT_STATES"]
        self.environment["STUB_ACCOUNT_STATES"] = json.dumps({str(alias): str(self.state_file)})
        _ = (self.root / "bin/codex").write_text(RECOVERY_STUB.replace("__PYTHON__", sys.executable))
        custom = {"type": "command", "command": "explicitly disabled custom", "timeout": 20}
        original = json.dumps({"hooks": {"PostToolUse": [{"matcher": "apply_patch", "hooks": [
            {"type": "command", "command": RETIRED_COMMAND, "timeout": 99}, custom,
        ]}]}})
        source = [f"{registry}:post_tool_use:0:1" for registry in (self.hooks_file, alias_registry)]
        destination = [f"{registry}:post_tool_use:0:0" for registry in (self.hooks_file, alias_registry)]
        stale = [f"{registry}:post_tool_use:97:0" for registry in (self.hooks_file, alias_registry)]
        unrelated = f"{self.root / 'other-hooks.json'}:stop:0:0"
        initial = {"trust": {unrelated: "other registry hash", **dict.fromkeys(stale, "stale hash")}, "disabled": source}
        for stop_point in ("after journal write", "after registry replacement", "after trust write", "before journal removal"):
            with self.subTest(complete_disabled_move=stop_point):
                journal.unlink(missing_ok=True)
                _ = self.hooks_file.write_text(original)
                _ = self.state_file.write_text(json.dumps(initial))
                stopped = subprocess.run(
                    [sys.executable, "-c", INTERRUPTED_REMOVAL, stop_point,
                     str(journal), str(self.hooks_file), str(INSTALLER), "install"],
                    env=self.environment, text=True, capture_output=True, check=False,
                    cwd=INSTALLER.resolve().parents[2], timeout=TEST_HANG_GUARD_SECS,
                )
                self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stdout + stopped.stderr)
                if stop_point == "after journal write":
                    recorded = cast(dict[str, object], json.loads(journal.read_text()))
                    groups = cast(dict[str, dict[str, list[str]]], recorded["configs"])
                    groups[str(self.codex_home / "config.toml")]["homes"].reverse()
                    _ = journal.write_text(json.dumps(recorded))
                    saved_journal = journal.read_bytes()
                    for problem, text in (
                        ("conflict", "saved hook setting conflicts with the journal"),
                        ("uncovered", "uncovered hook setting"),
                        ("config changes", "hook or trust destination changed"),
                    ):
                        with self.subTest(problem=problem):
                            trust = cast(dict[str, str], initial["trust"]).copy()
                            if problem == "conflict":
                                trust[stale[0]] = "different hash"
                            elif problem == "uncovered":
                                trust[f"{alias_registry}:post_tool_use:98:0"] = "new hash"
                            else:
                                alias_config.unlink()
                                alias_config.symlink_to(self.root / "other-config.toml")
                            _ = self.state_file.write_text(json.dumps({**initial, "trust": trust}))
                            try:
                                refused = self.run_installer("install")
                                self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                                self.assertIn(text, refused.stderr)
                                self.assertEqual(journal.read_bytes(), saved_journal)
                                self.assertEqual(self.hooks_file.read_text(), original)
                                self.assertEqual(self.trust(), trust)
                            finally:
                                if problem == "config changes":
                                    alias_config.unlink()
                                    alias_config.symlink_to(self.codex_home / "config.toml")
                                _ = self.state_file.write_text(json.dumps(initial))
                                _ = self.hooks_file.write_text(original)
                                _ = journal.write_bytes(saved_journal)
                result = self.run_installer("install")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                managed: set[str] = set()
                for home, key in zip((self.codex_home, alias), destination):
                    with mock.patch.object(self, "codex_home", home):
                        entries = self.listed_handlers()
                    matching = next(entry for entry in entries if entry["command"] == custom["command"])
                    self.assertEqual((matching["key"], matching["trustStatus"], matching["enabled"]),
                                     (key, "untrusted", False))
                    commands = {hook.command for hook in codex_hooks.HOOKS}
                    managed.update(cast(str, entry["key"]) for entry in entries if entry["command"] in commands)
                state = self.state()
                self.assertCountEqual(cast(list[str], state["disabled"]), destination)
                self.assertEqual({key: value for key, value in self.trust().items() if key not in managed},
                                 {unrelated: "other registry hash"})
                with self.assertRaises(FileNotFoundError):
                    _ = journal.read_bytes()
        alias_config.unlink()
        self.environment["STUB_ACCOUNT_STATES"] = states

    def assert_staged_disabled_migration(self, alias: Path) -> None:
        linked_state = self.root / "staged-linked-state.json"
        homes = ((self.codex_home, self.state_file), (alias, linked_state))
        self.environment["STUB_ACCOUNT_STATES"] = json.dumps({str(alias): str(linked_state)})
        handler = {"type": "command", "command": "custom identical handler", "timeout": 20}
        group = {"matcher": "apply_patch", "hooks": [handler, handler]}
        _ = self.hooks_file.write_text(json.dumps({"hooks": {"PostToolUse": [group]}}))
        handler_hash = cast(str, self.listed_handlers()[0]["currentHash"])
        marker = self.hooks_file.with_name(".codex-hooks-install.json")
        removable = {"type": "command", "command": RETIRED_COMMAND, "timeout": 99}
        original = json.dumps({"hooks": {"PostToolUse": [{**group, "hooks": [removable, handler, handler]}]}})
        for boundary, staged_count, published, final_count in (
            ("after journal write", 0, False, 0),
            ("version 6 before replacement", 0, False, 0),
            (f"after trust write:{self.codex_home}:1", 1, False, 0),
            (f"after trust write:{alias}:1", 2, False, 0),
            ("after registry replacement", 2, True, 0),
            (f"after trust write:{self.codex_home}:2", 2, True, 1),
            (f"after trust write:{alias}:2", 2, True, 2),
            ("before journal removal", 2, True, 2),
        ):
            with self.subTest(staged_registry=boundary):
                marker.unlink(missing_ok=True)
                _ = self.hooks_file.write_text(original)
                for index, (home, config_state) in enumerate(homes):
                    slot = f"{home / 'hooks.json'}:post_tool_use:0:{index + 1}"
                    _ = config_state.write_text(json.dumps({"trust": {slot: handler_hash}, "disabled": [slot]}))
                upgrade = boundary == "version 6 before replacement"
                stop_point = "after journal write" if upgrade else boundary
                stopped = subprocess.run(
                    [sys.executable, "-c", INTERRUPTED_REMOVAL, stop_point,
                     str(marker), str(self.hooks_file), str(INSTALLER), "install"],
                    env=self.environment, text=True, capture_output=True, check=False,
                    cwd=INSTALLER.resolve().parents[2], timeout=TEST_HANG_GUARD_SECS,
                )
                self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stdout + stopped.stderr)
                self.assertEqual(self.hooks_file.read_text() != original, published)
                self.assert_staged_settings(homes, handler_hash, staged_count, final_count)
                if upgrade:
                    record = cast(dict[str, object], json.loads(marker.read_text()))
                    record["version"] = 6
                    for plan in cast(dict[str, dict[str, object]], record["configs"]).values():
                        settings = cast(dict[str, dict[str, object]], plan["settings"])
                        for values in settings.values():
                            _ = values.pop("staged", None)
                    _ = marker.write_text(json.dumps(record))
                recovered = self.run_installer("install")
                self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
                self.assert_staged_settings(homes, handler_hash, 2, 2)
                with self.assertRaises(FileNotFoundError):
                    _ = marker.read_bytes()

    def assert_staged_settings(
        self, homes: tuple[tuple[Path, Path], ...], handler_hash: str, staged_count: int, final_count: int,
    ) -> None:
        for index, (home, config_state) in enumerate(homes):
            state = cast(dict[str, object], json.loads(config_state.read_text()))
            keys = [f"{home / 'hooks.json'}:post_tool_use:0:{slot}" for slot in range(3)]
            trust = cast(dict[str, str], state["trust"])
            actual = {key: trust[key] for key in keys if key in trust}
            if index < final_count:
                self.assertEqual(actual, {keys[index]: handler_hash})
                self.assertCountEqual(cast(list[str], state["disabled"]), [keys[index]])
            elif index < staged_count:
                self.assertEqual(actual, {})
                canonical = [f"{self.hooks_file}:post_tool_use:0:{slot}" for slot in range(3)] if index else []
                self.assertCountEqual(cast(list[str], state["disabled"]), keys + canonical)
            else:
                self.assertEqual(actual, {keys[index + 1]: handler_hash})
                self.assertCountEqual(cast(list[str], state["disabled"]), [keys[index + 1]])

    def assert_late_alias_recovery(self) -> None:
        (self.home / ".codex2" / "hooks.json").unlink()
        alias = self.home / ".codex3"
        alias.mkdir()
        alias_registry = alias / "hooks.json"
        alias_config = alias / "config.toml"
        alias_state = self.root / "late-alias-state.json"
        states = cast(dict[str, str], json.loads(self.environment["STUB_ACCOUNT_STATES"]))
        _ = (self.root / "bin/codex").write_text(RECOVERY_STUB.replace("__PYTHON__", sys.executable))
        custom = {"type": "command", "command": "late alias custom", "timeout": 20}
        matcher = "apply_patch"
        main_key = f"{self.hooks_file}:post_tool_use:0:0"
        new_key = f"{alias_registry}:post_tool_use:0:0"
        old_key = f"{alias_registry}:post_tool_use:0:1"
        other_key = f"{self.root / 'other-hooks.json'}:stop:0:0"
        retired = {"type": "command", "command": RETIRED_COMMAND, "timeout": 99}
        for version, published, extra in (
            (2, False, ""), (2, True, ""),
            (3, True, ""),
            (4, True, "shared config"),
            (2, False, "disabled move"),
            (2, True, "canonical without new homes"),
        ):
            with self.subTest(late_alias_version=version, registry_published=published, extra=extra):
                alias_registry.unlink(missing_ok=True)
                alias_config.unlink(missing_ok=True)
                shared = extra == "shared config"
                disabled = extra == "disabled move"
                second_file = self.state_file if shared else alias_state
                self.environment["STUB_ACCOUNT_STATES"] = json.dumps({**states, str(alias): str(second_file)})
                if shared:
                    alias_config.symlink_to(self.codex_home / "config.toml")
                marker = self.hooks_file.with_name(".codex-hooks-install.json")
                marker.unlink(missing_ok=True)
                _ = self.hooks_file.write_text(json.dumps({"hooks": {"PostToolUse": [
                    {"matcher": matcher, "hooks": [custom]},
                ]}}))
                if version == 3:
                    installed = self.run_installer("install")
                    self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
                replacement = self.hooks_file.read_text()
                listed = next(entry for entry in self.listed_handlers() if entry["command"] == custom["command"])
                handler_hash = cast(str, listed["currentHash"])
                previous = replacement.replace('"timeout": 20', '"timeout": 19.5', 1)
                if version in (2, 4):
                    previous = json.dumps({"hooks": {"PostToolUse": [
                        {"matcher": matcher, "hooks": [retired, custom]},
                    ]}})
                current = replacement if published else previous
                _ = self.hooks_file.write_text(current)
                _ = self.state_file.write_text(json.dumps({"trust": {}}))
                record: dict[str, object] = {
                    "version": version, "original_hash": hashlib.sha256(previous.encode()).hexdigest(),
                    "registry": replacement,
                }
                if version == 3:
                    record.update({"path": str(self.hooks_file), "homes": [str(self.codex_home)]})
                elif version == 4:
                    record["trust"] = [{
                        "home": str(self.codex_home), "config": str(self.codex_home / "config.toml"),
                        "retained": [], "unproved": {},
                        "edits": {main_key: None, new_key: {"trusted_hash": handler_hash}},
                    }]
                else:
                    record["trust"] = [{
                        "home": str(self.codex_home), "config": str(self.codex_home / "config.toml"),
                        "retained": [{"old_key": f"{self.hooks_file}:post_tool_use:0:1",
                                      "destination_key": main_key, "handler_hash": handler_hash, "trust": None}],
                        "obsolete_keys": [],
                    }]
                _ = marker.write_text(json.dumps(record))
                alias_registry.symlink_to(self.hooks_file)
                saved_key = new_key if published else old_key
                canonical_old = f"{self.hooks_file}:post_tool_use:0:1"
                stale = f"{alias_registry}:post_tool_use:73:0"
                state = {"trust": {saved_key: handler_hash, other_key: "other-source-hash"}}
                if shared:
                    state["trust"][stale] = "old alias hash"
                canonical_stale = f"{self.hooks_file}:post_tool_use:79:0"
                if disabled or extra == "canonical without new homes":
                    retained = [{"old_key": old_key, "destination_key": new_key,
                                 "handler_hash": handler_hash, "trust": None}] if disabled else []
                    records = cast(list[object], record["trust"])
                    records.append({"home": str(alias), "config": str(alias_config),
                                    "retained": retained, "obsolete_keys": []})
                    _ = marker.write_text(json.dumps(record))
                if extra == "canonical without new homes":
                    state["trust"][canonical_stale] = "old canonical hash"
                _ = second_file.write_text(json.dumps({
                    **state, "disabled": [old_key, canonical_old] if disabled else [],
                }))
                if version == 3:
                    with mock.patch.dict(self.environment, {"STUB_FAILED_READ": str(alias)}):
                        failed = self.run_installer("install")
                    self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
                    self.assertIn("fixture config read failed", failed.stderr)
                    self.assertTrue(marker.read_bytes())
                result = self.run_installer("install")
                if version != 3:
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("legacy journal lacks complete before and after values", result.stderr)
                    self.assertEqual(json.loads(marker.read_text()), record)
                    self.assertEqual(self.hooks_file.read_text(), current)
                    for home, state_file in ((self.codex_home, self.state_file), (alias, second_file)):
                        with mock.patch.object(self, "codex_home", home):
                            entry = next(item for item in self.listed_handlers() if item["command"] == custom["command"])
                        suffix = ":0" if published else ":1"
                        self.assertEqual((entry["key"], entry["trustStatus"], entry["enabled"]),
                                         (f"{home / 'hooks.json'}:post_tool_use:0{suffix}", "untrusted",
                                          not (disabled and home == alias)))
                        saved = cast(dict[str, object], json.loads(state_file.read_text()))
                        expected_trust = {other_key: "other-source-hash"} if home == alias or shared else {}
                        self.assertEqual(saved["trust"], expected_trust)
                        if home == alias:
                            self.assertEqual(saved["disabled"], [old_key, canonical_old] if disabled else [])
                    continue
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                for home, state_file, key, status in (
                    (self.codex_home, self.state_file, main_key, "untrusted"),
                    (alias, second_file, new_key, "trusted"),
                ):
                    with mock.patch.object(self, "codex_home", home):
                        entry = next(entry for entry in self.listed_handlers() if entry["command"] == custom["command"])
                    self.assertEqual((entry["key"], entry["trustStatus"]), (key, status))
                    saved = cast(dict[str, dict[str, str]], json.loads(state_file.read_text()))["trust"]
                    self.assertEqual(saved.get(key), handler_hash if status == "trusted" else None)
                    if home == alias:
                        self.assertEqual(saved[other_key], "other-source-hash")
                with self.assertRaises(FileNotFoundError):
                    _ = marker.read_bytes()

    def assert_install_migration(self, expected_active: dict[Path, dict[str, str | None]]) -> None:
        groups = self.groups()
        commands = [[cast(dict[str, object], handler)["command"] for handler in cast(list[object], group["hooks"])]
                    for group in groups[4:]]
        self.assertEqual(commands, [["custom duplicate", "custom duplicate"], ["custom control"]])
        for state_file, expected in expected_active.items():
            with self.subTest(state_file=state_file.name):
                state = cast(dict[str, dict[str, str]], json.loads(state_file.read_text()))
                self.assertEqual({key: state["trust"].get(key) for key in expected}, expected)

    def test_cleanup_leaves_untrusted_custom_sibling_untrusted(self) -> None:
        installed = self.run_installer("install")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        self.add_retired_custom_group("custom-untrusted")
        trusted = self.trust()
        self.clear_calls()

        result = self.run_installer("install")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.trust(), trusted)
        self.assertEqual([call["method"] for call in self.calls()].count("config/batchWrite"), 2)
        custom = next(entry for entry in self.listed_handlers() if entry["command"] == "custom-untrusted")
        self.assertEqual(custom["key"], f"{self.hooks_file}:post_tool_use:4:0")
        self.assertEqual(custom["trustStatus"], "untrusted")

    def test_cleanup_does_not_restore_trust_for_disabled_custom_sibling(self) -> None:
        installed = self.run_installer("install")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        self.add_retired_custom_group("custom-disabled")
        custom = next(entry for entry in self.listed_handlers() if entry["command"] == "custom-disabled")
        trusted = {**self.trust(), cast(str, custom["key"]): cast(str, custom["currentHash"])}
        self.save_trust(trusted)
        self.environment["STUB_DISABLED_COMMAND"] = "custom-disabled"
        self.clear_calls()

        result = self.run_installer("install")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.trust(), {key: value for key, value in trusted.items() if key != custom["key"]})
        self.assertEqual([call["method"] for call in self.calls()].count("config/batchWrite"), 2)
        moved = next(entry for entry in self.listed_handlers() if entry["command"] == "custom-disabled")
        self.assertEqual(moved["key"], f"{self.hooks_file}:post_tool_use:4:0")
        self.assertEqual(moved["trustStatus"], "untrusted")
        self.assertEqual(moved["enabled"], False)

    def assert_custom_command_preserved(self, command: str) -> subprocess.CompletedProcess[str]:
        _ = self.hooks_file.write_text(json.dumps({"hooks": {
            "PostToolUse": [{"matcher": "apply_patch", "hooks": [FN_HANDLER]},
                            {"matcher": "Write", "hooks": [{"type": "command", "command": command}]}, QUEUE_GROUP,
                            BERTH_SHELL_GROUP, WATCH_GROUP],
            "PreToolUse": PRE_GROUPS,
            **LIFECYCLE_GROUPS,
        }}, indent=4))
        before = self.hooks_file.read_bytes()

        result = self.run_installer("install")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.hooks_file.read_bytes(), before)
        return result

    def test_command_that_only_mentions_retired_script_stays_byte_for_byte(self) -> None:
        script = RETIRED_COMMAND.rsplit("/", 1)[1].removesuffix('"')
        result = self.assert_custom_command_preserved(f"printf '%s\\n' /archive/{script}")
        self.assertIn(str(self.hooks_file), result.stderr)
        self.assertIn("by hand", result.stderr)

    def test_retired_command_with_shell_suffix_stays_and_warns_about_file(self) -> None:
        result = self.assert_custom_command_preserved(RETIRED_COMMAND + "; true")
        self.assertEqual(result.stderr.splitlines(), [
            f"{self.hooks_file}: remove the remaining retired script handler by hand",
        ])

    def test_install_removes_retired_handlers_and_preserves_other_configuration(self) -> None:
        retired: dict[str, object] = {"type": "command", "command": RETIRED_COMMAND, "timeout": 10}
        other: dict[str, object] = {"type": "command", "command": "basedpyright", "timeout": 20}
        similar: dict[str, object] = {
            "type": "command", "command": RETIRED_COMMAND + ".backup", "timeout": 5,
        }
        absolute: dict[str, object] = {
            "type": "command", "command": RETIRED_COMMAND.replace("$HOME", str(self.home)), "timeout": 99,
        }
        retained_groups: list[dict[str, object]] = [
            {"matcher": "apply_patch", "hooks": [], "description": "old group"},
            {"matcher": "apply_patch", "hooks": [FN_HANDLER]},
            {"matcher": "Write", "hooks": [other, absolute, similar]},
            QUEUE_GROUP,
            BERTH_SHELL_GROUP,
            WATCH_GROUP,
        ]
        original_groups = [
            {**retained_groups[0], "hooks": [retired]},
            retained_groups[1],
            {**retained_groups[2], "hooks": [other, {**retired, "timeout": 99}, absolute, similar]},
            QUEUE_GROUP,
        ]
        _ = self.hooks_file.write_text(json.dumps({
            "description": "user configuration",
            "hooks": {"PostToolUse": original_groups, "PreToolUse": PRE_GROUPS, **LIFECYCLE_GROUPS},
        }))

        installed = self.run_installer("install")

        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        document = cast(dict[str, object], json.loads(self.hooks_file.read_text()))
        self.assertEqual(document, {
            "description": "user configuration",
            "hooks": {"PostToolUse": retained_groups, "PreToolUse": PRE_GROUPS, **LIFECYCLE_GROUPS},
        })
        self.assertEqual(installed.stderr.splitlines(), [
            f"{self.hooks_file}: remove the remaining retired script handler by hand",
        ])
        self.assertEqual(len(self.trust()), len(codex_hooks.HOOKS))
        self.assertIn(f"{self.hooks_file}:post_tool_use:1:0", self.trust())
        before = self.hooks_file.read_bytes()
        modified = self.hooks_file.stat().st_mtime_ns
        trust = self.trust()
        self.clear_calls()

        repeated = self.run_installer("install")

        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        self.assertEqual(self.hooks_file.read_bytes(), before)
        self.assertEqual(self.hooks_file.stat().st_mtime_ns, modified)
        self.assertEqual(self.trust(), trust)
        self.assertNotIn("config/batchWrite", [call["method"] for call in self.calls()])

    def test_relative_paths_resolve_before_app_server_changes_directory(self) -> None:
        """Relative home and binary overrides name the caller's files."""
        self.environment["CODEX_HOME"] = "codex-home"
        self.environment["PATH"] = "bin"
        installed = self.run_installer("install", cwd=self.root)
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        self.assertEqual(len(self.groups()), POST_TOOL_GROUP_COUNT)
        self.assertEqual(self.state()["codex_home"], str(self.codex_home))
        self.environment["CODEX_BIN"] = "bin/codex"
        checked = self.run_installer("check", cwd=self.root)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertEqual(self.state()["codex_home"], str(self.codex_home))

    def test_binary_override_refuses_a_symlink_to_the_account_launcher(self) -> None:
        alias = self.root / "codex-alias"
        alias.symlink_to(INSTALLER.resolve().parents[1] / "accounts/bin/codex")
        self.environment["CODEX_BIN"] = str(alias)
        result = self.run_installer("install")
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertEqual(result.stderr.splitlines(), [f"codex hooks: install: CODEX_BIN points to a launcher: {alias}"])
        self.assertFalse(self.hooks_file.exists())

    def test_installer_refuses_when_the_only_installed_codex_is_a_launcher(self) -> None:
        installed = self.home / ".local/bin/codex"
        installed.parent.mkdir(parents=True)
        installed.symlink_to(INSTALLER.resolve().parents[1] / "accounts/bin/codex")
        self.environment["PATH"] = str(self.home)
        result = self.run_installer("install")
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertEqual(result.stderr.splitlines(), [f"codex hooks: install: codex program not found (looked in PATH and {installed})"])
        self.assertFalse(self.hooks_file.exists())

    def test_trusted_later_copy_wins_without_retrusting_first(self) -> None:
        """A trusted duplicate satisfies check and install without a write."""
        duplicate = {"matcher": "apply_patch", "hooks": [FN_HANDLER]}
        _ = self.hooks_file.write_text(json.dumps({"hooks": {"PostToolUse": [duplicate, duplicate]}}))
        first = self.run_installer("install")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        state = self.state()
        trust = cast(dict[str, str], state["trust"])
        self.assertEqual(len(trust), len(codex_hooks.HOOKS))
        first_key = next(key for key in trust if key.endswith(":post_tool_use:0:0"))
        second_key = first_key.replace(":0:0", ":1:0")
        trust[second_key] = trust.pop(first_key)
        state["calls"] = []
        _ = self.state_file.write_text(json.dumps(state))
        checked = self.run_installer("check")
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        installed = self.run_installer("install")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        self.assertNotIn("config/batchWrite", [call["method"] for call in self.calls()])
        self.assertEqual(self.trust(), trust)
        self.assertEqual(len(self.groups()), POST_TOOL_GROUP_COUNT + 1)

    def test_same_handler_under_other_matcher_does_not_count(self) -> None:
        existing = {"matcher": "Write", "hooks": [FN_HANDLER]}
        _ = self.hooks_file.write_text(json.dumps({"hooks": {"PostToolUse": [existing]}}))
        result = self.run_installer("install")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.groups(), [existing,
                         {"matcher": "apply_patch", "hooks": [FN_HANDLER]}, QUEUE_GROUP, BERTH_SHELL_GROUP, WATCH_GROUP])

    def test_queue_drain_registers_and_trusts_both_events_with_one_adapter(self) -> None:
        installed = self.run_installer("install")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        handlers = [entry for entry in self.listed_handlers() if entry["command"] == QUEUE_COMMAND]
        self.assertEqual([(entry["eventName"], entry["matcher"], entry["trustStatus"], entry["enabled"])
                          for entry in handlers],
                         [("postToolUse", "*", "trusted", True), ("sessionStart", "*", "trusted", True)])

    def test_install_repairs_managed_and_unmanaged_float_timeouts(self) -> None:
        directory = self.root / "config"
        directory.mkdir()
        self.environment["CONF_DIR"] = str(directory)
        for seconds, expected, user_seconds, user_expected, retire in (
            (10.0, 10, 5.0, 5, False), (10.25, 11, 5.25, 6, False), (10.25, 11, 5.25, 6, True),
        ):
            with self.subTest(seconds=seconds, retire=retire):
                _ = write_config_fixture(directory / "copies.conf", f"guard_timeout_seconds={seconds}\n")
                handler = {"type": "command", "command": GUARD_COMMAND, "timeout": seconds}
                user_handler = {"type": "command", "command": "user-hook", "timeout": user_seconds,
                                "statusMessage": "Running the user hook"}
                retired = [{"type": "command", "command": RETIRED_COMMAND}] if retire else []
                _ = self.hooks_file.write_text(json.dumps({"hooks": {
                    "PreToolUse": [{"matcher": "Bash", "hooks": [*retired, handler]}],
                    "PostToolUse": [{"matcher": "Edit|Write", "hooks": [*retired, user_handler]}],
                }}))
                self.state_file.unlink(missing_ok=True)
                before = self.run_installer("check")
                self.assertEqual(before.returncode, 1)
                self.assertIn("hooks/list warnings: failed to parse hooks config", before.stderr)
                self.assertIn("expected u64", before.stderr)
                installed = self.run_installer("install")
                self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
                groups = self.groups("PreToolUse")
                handlers = cast(list[dict[str, object]], groups[0]["hooks"])
                self.assertIs(type(handlers[0]["timeout"]), int)
                self.assertEqual(handlers[0]["timeout"], expected)
                self.assertEqual(len(groups), len(PRE_GROUPS))
                user_group = self.groups()[0]
                self.assertEqual(user_group, {"matcher": "Edit|Write", "hooks": [
                    {**user_handler, "timeout": user_expected}]})
                user_handlers = cast(list[dict[str, object]], user_group["hooks"])
                self.assertIs(type(user_handlers[0]["timeout"]), int)
                checked = self.run_installer("check")
                self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
                self.assertEqual(checked.stdout.splitlines(), [
                    f"{hook.name} codex hook: trusted" for hook in codex_hooks.HOOKS])
                self.assertEqual(checked.stderr, "")

    def test_install_reports_the_field_that_does_not_match_the_codex_listing(self) -> None:
        self.environment["STUB_CHANGED_COMMAND"] = QUEUE_COMMAND
        cases = (("eventName", "session_start"), ("matcher", None),
                 ("handlerType", "prompt"), ("timeoutSec", 20), ("command", "other-command"))
        for field, value in cases:
            with self.subTest(field=field):
                self.environment["STUB_LIST_FIELD"] = field
                self.environment["STUB_LIST_VALUE"] = json.dumps(value)
                result = self.run_installer("install")
                self.assertEqual(result.returncode, 1)
                self.assertIn("codex hooks: install: queue-start: hooks/list", result.stderr)
                self.assertIn(field, result.stderr)
                if field != "command":
                    self.assertIn(f"got {value!r}", result.stderr)
                self.assertIn("queue-start codex hook: absent", result.stdout.splitlines())

    def test_install_reports_codex_listing_warnings_and_errors(self) -> None:
        for kind in ("warnings", "errors"):
            with self.subTest(kind=kind):
                name = "STUB_LIST_" + kind.upper()
                self.environment[name] = "failed to parse hooks config: invalid type: map, expected u64"
                result = self.run_installer("install")
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"codex hooks: hooks/list {kind}: " + self.environment[name], result.stderr)
                self.assertIn("codex hooks: install: queue-start:", result.stderr)
                del self.environment[name]

    def test_context_hooks_are_listed_and_trusted_for_each_event(self) -> None:
        installed = self.run_installer("install")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        contexts = [entry for entry in self.listed_handlers() if entry["command"] == STE_COMMAND]
        self.assertEqual([(entry["eventName"], entry["matcher"], entry["trustStatus"], entry["enabled"])
                          for entry in contexts],
                         [("sessionStart", "*", "trusted", True), ("subagentStart", "*", "trusted", True)])
        trust = self.trust()
        subagent_key = cast(str, contexts[1]["key"])
        trust[subagent_key] = "stale hash"
        self.save_trust(trust)
        checked = self.run_installer("check")
        self.assertEqual(checked.returncode, 1, checked.stdout + checked.stderr)
        self.assertIn("ste codex hook: trusted", checked.stdout.splitlines())
        self.assertIn("ste-subagent codex hook: modified", checked.stdout.splitlines())
        self.clear_calls()
        repaired = self.run_installer("install")
        self.assertEqual(repaired.returncode, 0, repaired.stdout + repaired.stderr)
        writes = [call for call in self.calls() if call["method"] == "config/batchWrite"]
        self.assertEqual(len(writes), 1)
        params = cast(dict[str, object], writes[0]["params"])
        edits = cast(list[dict[str, object]], params["edits"])
        self.assertEqual(list(cast(dict[str, object], edits[0]["value"])), [subagent_key])

    def test_context_hooks_with_narrow_matchers_do_not_satisfy_install(self) -> None:
        narrow = {"SessionStart": [{**STE_GROUP, "matcher": "startup|resume"}],
                  "SubagentStart": [{**STE_GROUP, "matcher": "apply_patch"}]}
        _ = self.hooks_file.write_text(json.dumps({"hooks": narrow}))
        installed = self.run_installer("install")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        for event, original in narrow.items():
            self.assertEqual(self.groups(event), [*original, *LIFECYCLE_GROUPS[event]])
        contexts = [entry for entry in self.listed_handlers() if entry["command"] == STE_COMMAND]
        self.assertEqual([(entry["matcher"], entry["trustStatus"]) for entry in contexts],
                         [("startup|resume", "untrusted"), ("*", "trusted"),
                          ("apply_patch", "untrusted"), ("*", "trusted")])

    def test_context_trust_survives_retired_sibling_removal(self) -> None:
        installed = self.run_installer("install")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        document = cast(dict[str, object], json.loads(self.hooks_file.read_text()))
        hooks = cast(dict[str, object], document["hooks"])
        hooks["SessionStart"] = [{"matcher": "*", "hooks": [
            {"type": "command", "command": RETIRED_COMMAND},
            {"type": "command", "command": STE_COMMAND, "timeout": 10},
        ]}]
        _ = self.hooks_file.write_text(json.dumps(document))
        trust = self.trust()
        restored_key = f"{self.hooks_file}:session_start:0:0"
        trust[f"{self.hooks_file}:session_start:0:1"] = trust.pop(restored_key)
        self.save_trust(trust)
        self.clear_calls()
        repaired = self.run_installer("install")
        self.assertEqual(repaired.returncode, 0, repaired.stdout + repaired.stderr)
        self.assertEqual(self.groups("SessionStart"), LIFECYCLE_GROUPS["SessionStart"])
        writes = [call for call in self.calls() if call["method"] == "config/batchWrite"]
        self.assertEqual(len(writes), 2)
        params = cast(dict[str, object], writes[-1]["params"])
        edits = cast(list[dict[str, object]], params["edits"])
        self.assertCountEqual([edit["keyPath"] for edit in edits], [
            f"hooks.state.{json.dumps(restored_key)}", f"hooks.state.{json.dumps(restored_key[:-1] + '1')}",
        ])
        self.assertEqual(self.trust()[restored_key], trust[f"{self.hooks_file}:session_start:0:1"])

    def test_modified_entry_is_trusted_again(self) -> None:
        first = self.run_installer("install")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        state = self.state()
        trust = cast(dict[str, str], state["trust"])
        key = next(iter(trust))
        trust[key] = "stale hash"
        state["calls"] = []
        _ = self.state_file.write_text(json.dumps(state))
        second = self.run_installer("install")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("config/batchWrite", [call["method"] for call in self.calls()])
        self.assertNotEqual(cast(dict[str, str], self.state()["trust"])[key], "stale hash")
        self.assertEqual(len(self.groups()), POST_TOOL_GROUP_COUNT)

    def test_only_modified_hook_is_retrusted(self) -> None:
        first = self.run_installer("install")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        trust = self.trust()
        fn_key = next(key for key in trust if key.endswith(":post_tool_use:0:0"))
        berth_key = next(key for key in trust if key.endswith(":pre_tool_use:0:0"))
        fn_hash = trust[fn_key]
        trust[berth_key] = "stale hash"
        self.save_trust(trust)
        self.clear_calls()

        result = self.run_installer("install")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.trust()[fn_key], fn_hash)
        writes = [call for call in self.calls() if call["method"] == "config/batchWrite"]
        self.assertEqual(len(writes), 1)
        params = cast(dict[str, object], writes[0]["params"])
        edits = cast(list[dict[str, object]], params["edits"])
        self.assertEqual(list(cast(dict[str, object], edits[0]["value"])), [berth_key])
        self.assertNotEqual(self.trust()[berth_key], "stale hash")

    def test_check_names_berth_when_fn_is_trusted(self) -> None:
        installed = self.run_installer("install")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        fn_line = "fn-length codex hook: trusted"
        guard_line = "scratch-guard codex hook: trusted"
        hold_line = "build-hold-guard codex hook: trusted"
        # The transcript guards follow the build-hold guard in the handler order.
        start_lines = ["transcript-guard codex hook: trusted", "transcript-guard-patch codex hook: trusted",
                       "ste codex hook: trusted", "ste-subagent codex hook: trusted",
                       "queue-start codex hook: trusted", "staff-start codex hook: trusted", "queue-tools codex hook: trusted",
                       "compaction-marker codex hook: trusted", "compaction-clear-turn codex hook: trusted",
                       "compaction-clear-end codex hook: trusted",
                       "turn-end codex hook: trusted", "berth-shell codex hook: trusted", "self-edit-watch codex hook: trusted",
                       *(f"{hook.name} codex hook: trusted" for hook in codex_hooks.LIVE_ROLE_HOOKS)]

        trust = self.trust()
        berth_key = next(key for key in trust if key.endswith(":pre_tool_use:0:0"))
        del trust[berth_key]
        self.save_trust(trust)
        untrusted = self.run_installer("check")
        self.assertEqual(untrusted.returncode, 1)
        self.assertEqual(untrusted.stdout.splitlines(),
                         [fn_line, "berth codex hook: untrusted", guard_line, hold_line, *start_lines])

        trust[berth_key] = "stale hash"
        self.save_trust(trust)
        modified = self.run_installer("check")
        self.assertEqual(modified.returncode, 1)
        self.assertEqual(modified.stdout.splitlines(),
                         [fn_line, "berth codex hook: modified", guard_line, hold_line, *start_lines])

        restored = self.run_installer("install")
        self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)
        self.environment["STUB_DISABLED_COMMAND"] = BERTH_COMMAND
        disabled = self.run_installer("check")
        self.assertEqual(disabled.returncode, 1)
        self.assertEqual(disabled.stdout.splitlines(),
                         [fn_line, "berth codex hook: disabled", guard_line, hold_line, *start_lines])
        failed_install = self.run_installer("install")
        self.assertEqual(failed_install.returncode, 1)
        self.assertEqual(failed_install.stdout.splitlines(),
                         [fn_line, "berth codex hook: disabled", guard_line, hold_line, *start_lines])
        self.assertIn("codex hooks: install: berth: trustStatus='trusted', enabled=False", failed_install.stderr)
        _ = self.environment.pop("STUB_DISABLED_COMMAND")

        _ = self.hooks_file.write_text(json.dumps({"hooks": {"PostToolUse": self.groups()[:1]}}))
        absent = self.run_installer("check")
        self.assertEqual(absent.returncode, 1)
        self.assertEqual(absent.stdout.splitlines(),
                         [fn_line, "berth codex hook: absent", "scratch-guard codex hook: absent",
                          "build-hold-guard codex hook: absent", "transcript-guard codex hook: absent",
                          "transcript-guard-patch codex hook: absent", "ste codex hook: absent",
                          "ste-subagent codex hook: absent", "queue-start codex hook: absent", "staff-start codex hook: absent",
                          "queue-tools codex hook: absent", "compaction-marker codex hook: absent",
                          "compaction-clear-turn codex hook: absent",
                          "compaction-clear-end codex hook: absent", "turn-end codex hook: absent",
                          "berth-shell codex hook: absent", "self-edit-watch codex hook: absent",
                          *(f"{hook.name} codex hook: absent" for hook in codex_hooks.LIVE_ROLE_HOOKS)])

    def test_check_reports_absent_untrusted_modified_and_disabled(self) -> None:
        absent = self.run_installer("check")
        self.assertEqual(absent.returncode, 1)
        self.assertIn("fn-length codex hook: absent", absent.stdout + absent.stderr)
        _ = self.hooks_file.write_text(json.dumps({"hooks": {"PostToolUse": [
            {"matcher": "apply_patch", "hooks": [FN_HANDLER]},
        ]}}))
        untrusted = self.run_installer("check")
        self.assertEqual(untrusted.returncode, 1)
        self.assertIn("fn-length codex hook: untrusted", untrusted.stdout + untrusted.stderr)
        installed = self.run_installer("install")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        trusted = self.run_installer("check")
        self.assertEqual(trusted.returncode, 0, trusted.stdout + trusted.stderr)
        state = self.state()
        trust = cast(dict[str, str], state["trust"])
        trust[next(iter(trust))] = "stale hash"
        _ = self.state_file.write_text(json.dumps(state))
        modified = self.run_installer("check")
        self.assertEqual(modified.returncode, 1)
        self.assertIn("fn-length codex hook: modified", modified.stdout + modified.stderr)
        self.environment["STUB_DISABLED"] = "1"
        disabled = self.run_installer("check")
        self.assertEqual(disabled.returncode, 1)
        self.assertIn("fn-length codex hook: disabled", disabled.stdout + disabled.stderr)

    @process_boundary
    def test_dead_app_server_is_reported(self) -> None:
        executable = Path(self.environment["PATH"]) / "codex"
        _ = executable.write_text("#!/bin/sh\nexit 7\n")
        result = self.run_installer("install")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("codex hooks: install: app-server closed before replying", result.stderr)

    def started_server(self, script: str) -> codex_hooks.AppServer:
        executable = Path(self.environment["PATH"]) / "codex"
        _ = executable.write_text(script)
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            server = codex_hooks.AppServer(str(executable), str(self.codex_home))
        self.addCleanup(server.close)
        return server

    # A server that ends is met either by the write of the request or by the read of the reply,
    # whichever comes first. The two tests below fix the order each way; both must read the same.
    def test_a_server_gone_before_the_request_is_written_reads_as_closed(self) -> None:
        server = self.started_server("#!/bin/sh\nexit 7\n")
        _ = server.process.wait(timeout=TEST_HANG_GUARD_SECS)
        with self.assertRaisesRegex(codex_hooks.HookError, "^app-server closed before replying$"):
            _ = server.call("initialize", {})

    def test_a_server_that_ends_after_reading_the_request_reads_as_closed(self) -> None:
        server = self.started_server("#!/bin/sh\nread line\nexit 7\n")
        with self.assertRaisesRegex(codex_hooks.HookError, "^app-server closed before replying$"):
            _ = server.call("initialize", {})

    def test_invalid_hooks_json_is_unchanged(self) -> None:
        original = b"{ invalid json\n"
        _ = self.hooks_file.write_bytes(original)
        result = self.run_installer("install")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn(f"codex hooks: install: {self.hooks_file}", result.stderr)
        self.assertEqual(self.hooks_file.read_bytes(), original)
        self.assertFalse(self.state_file.exists())

    def test_batch_write_refusal_reports_server_error(self) -> None:
        self.environment["STUB_REFUSE"] = "1"
        result = self.run_installer("install")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr.strip(), "codex hooks: install: config/batchWrite: invalid config key: hooks.state")

    def test_legacy_install_journals_are_refused_and_revoke_trust(self) -> None:
        self.assert_legacy_install_recovery()

    def assert_legacy_install_recovery(self) -> None:
        retired = {"type": "command", "command": RETIRED_COMMAND, "timeout": 99}
        unique = {"type": "command", "command": "custom unique", "timeout": 15}
        duplicate = {**unique, "command": "custom ambiguous"}
        post = {"type": "command", "command": "custom post", "timeout": 20}
        original = json.dumps({"hooks": {"PostToolUse": [
            {"matcher": "apply_patch", "hooks": [retired, unique]},
            {"matcher": "apply_patch", "hooks": [retired, duplicate, duplicate]},
            {"matcher": "apply_patch", "hooks": [post]},
        ]}})
        replacement = json.dumps({"hooks": {"PostToolUse": [
            {"matcher": "apply_patch", "hooks": [unique]},
            {"matcher": "apply_patch", "hooks": [duplicate, duplicate]},
            {"matcher": "apply_patch", "hooks": [post]},
        ]}})
        _ = self.hooks_file.write_text(original)
        entries = {entry["key"]: entry for entry in self.listed_handlers()}
        unique_slot = f"{self.hooks_file}:post_tool_use:0"
        duplicate_slot = f"{self.hooks_file}:post_tool_use:1"
        unique_hash = cast(str, entries[f"{unique_slot}:1"]["currentHash"])
        duplicate_hash = cast(str, entries[f"{duplicate_slot}:1"]["currentHash"])
        initial = {f"{unique_slot}:1": unique_hash, f"{duplicate_slot}:1": duplicate_hash,
                   f"{duplicate_slot}:0": duplicate_hash}
        self.save_trust(initial)
        record: dict[str, object] = {
            "version": 1, "home": str(self.codex_home), "config": str(self.codex_home / "config.toml"),
            "original_hash": hashlib.sha256(original.encode()).hexdigest(),
            "registry_hash": hashlib.sha256(replacement.encode()).hexdigest(),
            "trust": [entry for entry in self.listed_handlers() if entry["trustStatus"] == "trusted"],
        }
        journal = self.hooks_file.with_name(".codex-hooks-install.json")
        for name, current in (
            ("original", original),
            ("replaced", replacement),
            ("archived", replacement),
            ("unrelated", replacement + "\n"),
            ("retargeted config", original),
        ):
            with self.subTest(legacy=name):
                for evidence in self.codex_home.glob(".codex-hooks-install-recovery-*.json"):
                    evidence.unlink()
                _ = self.hooks_file.write_text(current)
                self.save_trust(initial)
                recorded = {**record, "config": str(self.root / "wrong.toml")} if name == "retargeted config" else record
                _ = journal.write_text(json.dumps(recorded))
                if name == "archived":
                    stopped = subprocess.run(
                        [sys.executable, "-c", INTERRUPTED_REMOVAL, "after recovery record",
                         str(journal), str(self.hooks_file), str(INSTALLER), "install"],
                        env=self.environment, text=True, capture_output=True, check=False,
                        cwd=INSTALLER.resolve().parents[2], timeout=TEST_HANG_GUARD_SECS,
                    )
                    self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stdout + stopped.stderr)
                    self.assertEqual(json.loads(journal.read_text()), record)
                    self.assertEqual(self.trust(), initial)
                result = self.run_installer("install")
                if name in {"unrelated", "retargeted config"}:
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    reason = ("registry matches neither legacy install hash" if name == "unrelated"
                              else "hook or trust destination changed")
                    self.assertIn(reason, result.stderr)
                    self.assertEqual(self.hooks_file.read_text(), current)
                    self.assertEqual(self.trust(), initial)
                    self.assertEqual(json.loads(journal.read_text()), recorded)
                    continue
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn("legacy journal lacks complete before and after values", result.stderr)
                self.assertEqual(self.hooks_file.read_text(), current)
                self.assertEqual(self.trust(), {})
                self.assertEqual(json.loads(journal.read_text()), record)
                self.assertEqual([(entry["command"], entry["trustStatus"]) for entry in self.listed_handlers()
                                  if entry["command"] != RETIRED_COMMAND],
                                 [(unique["command"], "untrusted"), (duplicate["command"], "untrusted"),
                                  (duplicate["command"], "untrusted"), (post["command"], "untrusted")])
                evidence, = self.codex_home.glob(".codex-hooks-install-recovery-*.json")
                saved = cast(dict[str, object], json.loads(evidence.read_text()))
                self.assertEqual(saved["journal"], record)
                self.assertEqual(saved["revoked"], {
                    str(self.codex_home / "config.toml"): {key: {"trusted_hash": value} for key, value in initial.items()},
                })

        self.assert_shared_legacy_recovery(journal, original, replacement, record, initial, unique_hash, duplicate_hash)

    def assert_shared_legacy_recovery(
        self, journal: Path, original: str, replacement: str, record: dict[str, object],
        initial: dict[str, str], unique_hash: str, duplicate_hash: str,
    ) -> None:
        linked_home = self.home / ".codex2"
        linked_home.mkdir()
        linked_hooks = linked_home / "hooks.json"
        linked_hooks.symlink_to(self.hooks_file)
        linked_state = self.root / "legacy-linked-state.json"
        linked_config = linked_home / "config.toml"
        executable = self.root / "bin/codex"
        _ = executable.write_text(RECOVERY_STUB.replace("__PYTHON__", sys.executable))
        shared_config = self.codex_home / "config.toml"
        other_key = f"{self.root / 'other-hooks.json'}:stop:0:0"
        for scenario, stop_point, fault in (
            ("original", "", ""),
            ("separate configs", "", ""),
            ("shared config", "", ""),
            ("canonical and alias keys", "", ""),
            ("saved evidence", "after recovery record", ""),
            ("between home writes", "after trust write", ""),
            ("before removal", "before journal removal", ""),
            ("second read fails", "", "STUB_FAILED_READ"),
            ("second write is unsaved", "", "STUB_UNSAVED_WRITE"),
            ("second config changes", "after recovery record", "retarget"),
            ("new trust before verification", "", "new trust"),
        ):
            with self.subTest(shared_legacy=scenario):
                for evidence in self.codex_home.glob(".codex-hooks-install-recovery-*.json"):
                    evidence.unlink()
                linked_config.unlink(missing_ok=True)
                if scenario == "shared config":
                    linked_config.symlink_to(shared_config)
                current = original if scenario == "original" else replacement
                _ = self.hooks_file.write_text(current)
                _ = journal.write_text(json.dumps(record))
                second_file = self.state_file if scenario == "shared config" else linked_state
                self.environment["STUB_ACCOUNT_STATES"] = json.dumps({str(linked_home): str(second_file)})
                first_prefix = f"{self.hooks_file}:post_tool_use"
                second_prefix = f"{linked_hooks}:post_tool_use"
                first_stale = f"{first_prefix}:88:0"
                second_stale = f"{second_prefix}:88:0"
                canonical_only = {f"{first_prefix}:94:0": "old canonical hash", f"{first_prefix}:0:0": unique_hash}
                added_key = f"{first_prefix}:95:0"
                disabled = f"{second_prefix}:0:0"
                first = {**initial, other_key: "other-source-hash"}
                second = {other_key: "other-source-hash"}
                if scenario == "original":
                    second[f"{second_prefix}:1:2"] = duplicate_hash
                else:
                    first[first_stale] = "old-first-hash"
                    second.update({second_stale: "old-second-hash", f"{second_prefix}:1:0": duplicate_hash,
                                   disabled: unique_hash})
                    if scenario == "canonical and alias keys":
                        second.update(canonical_only)
                if second_file == self.state_file:
                    first.update(second)
                _ = self.state_file.write_text(json.dumps({"trust": first,
                                                           "disabled": [disabled] if second_file == self.state_file else []}))
                if second_file != self.state_file:
                    _ = second_file.write_text(json.dumps({"trust": second,
                                                           "disabled": [] if scenario == "original" else [disabled]}))
                if stop_point:
                    stopped = subprocess.run(
                        [sys.executable, "-c", INTERRUPTED_REMOVAL, stop_point,
                         str(journal), str(self.hooks_file), str(INSTALLER), "install"],
                        env=self.environment, text=True, capture_output=True, check=False,
                        cwd=INSTALLER.resolve().parents[2], timeout=TEST_HANG_GUARD_SECS,
                    )
                    if stop_point == "before journal removal":
                        self.assertEqual(stopped.returncode, 1, stopped.stdout + stopped.stderr)
                        self.assertIn("legacy journal lacks complete before and after values", stopped.stderr)
                        self.assertEqual(json.loads(journal.read_text()), record)
                    else:
                        self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stdout + stopped.stderr)
                if fault:
                    if fault == "retarget":
                        linked_config.symlink_to(self.root / "other-config.toml")
                        try:
                            refused = self.run_installer("install")
                        finally:
                            linked_config.unlink()
                        reason = "hook or trust destination changed"
                    elif fault == "new trust":
                        with mock.patch.dict(self.environment, {"STUB_COVERAGE_HOME": str(linked_home),
                                                                "STUB_COVERAGE_KEY": added_key}):
                            refused = self.run_installer("install")
                        reason = "uncovered hook trust"
                    else:
                        with mock.patch.dict(self.environment, {fault: str(linked_home)}):
                            refused = self.run_installer("install")
                        reason = ("fixture config read failed" if fault == "STUB_FAILED_READ"
                                  else "saved hook trust does not match the journal")
                    self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                    self.assertIn(reason, refused.stderr)
                    self.assertTrue(journal.read_bytes())
                    failed_state = cast(dict[str, dict[str, object]], json.loads(second_file.read_text()))
                    if fault == "new trust":
                        self.assertEqual(failed_state["trust"][added_key], "added after planning")
                    else:
                        self.assertEqual(failed_state["trust"][second_stale], "old-second-hash")
                recovered = self.run_installer("install")
                self.assertEqual(recovered.returncode, 1, recovered.stdout + recovered.stderr)
                self.assertEqual(recovered.stdout, "")
                self.assertIn("legacy journal lacks complete before and after values", recovered.stderr)
                self.assertEqual(self.hooks_file.read_text(), current)
                for home, state_file, stale in ((self.codex_home, self.state_file, first_stale),
                                                (linked_home, second_file, second_stale)):
                    with mock.patch.object(self, "codex_home", home):
                        entries = self.listed_handlers()
                    status = [(entry["trustStatus"], entry["enabled"]) for entry in entries
                              if entry["command"] in {"custom unique", "custom ambiguous"}]
                    primary = home == self.codex_home
                    expected = [("untrusted", True), ("untrusted", True), ("untrusted", True)]
                    if scenario != "original" and not primary:
                        expected[0] = ("untrusted", False)
                    self.assertEqual(status, expected, home)
                    state = cast(dict[str, object], json.loads(state_file.read_text()))
                    trust = cast(dict[str, str], state["trust"])
                    self.assertNotIn(stale, trust)
                    self.assertEqual(trust, {other_key: "other-source-hash"})
                    if scenario == "canonical and alias keys" and not primary:
                        self.assertEqual(state["disabled"], [disabled])
                    for entry in entries:
                        if entry["command"] in {"custom unique", "custom ambiguous"}:
                            key = cast(str, entry["key"])
                            expected_hash = entry["currentHash"] if entry["trustStatus"] == "trusted" else None
                            self.assertEqual(trust.get(key), expected_hash)
                archive, = self.codex_home.glob(".codex-hooks-install-recovery-*.json")
                evidence = cast(dict[str, object], json.loads(archive.read_text()))
                if fault == "new trust":
                    second[added_key] = "added after planning"
                revoked: dict[str, dict[str, object]] = {
                    str(shared_config): {key: {"trusted_hash": value} for key, value in first.items() if key != other_key},
                }
                config = str(shared_config if second_file == self.state_file else linked_config)
                revoked.setdefault(config, {}).update(
                    (key, {"trusted_hash": value, **({"enabled": False} if key == disabled else {})})
                    for key, value in second.items() if key != other_key
                )
                self.assertEqual(evidence["revoked"], revoked)
                self.assertEqual(json.loads(journal.read_text()), record)


if __name__ == "__main__":
    _ = unittest.main()
