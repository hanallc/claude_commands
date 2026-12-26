"""Shared fixtures for stall watch tests."""
from __future__ import annotations

import ast
from collections.abc import Callable
from dataclasses import dataclass
import io
from contextlib import redirect_stderr, redirect_stdout
import json
import os
import shutil
import subprocess
import sys
import unittest
from threading import current_thread, main_thread
from types import ModuleType
from unittest import mock
from datetime import datetime
from pathlib import Path
from typing import ClassVar, cast, override
from zoneinfo import ZoneInfo
from scripts.lib import unit_runs
from scripts.lib.process_supervisor import ManagedProcess, launch
from scripts.lib.socket_test_support import shared_socket_directory, short_socket_directory
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import staff
from scripts.agents.remote import local_machine
from scripts.production.staff_test_support import (
    fixture_member, fixture_runtime_id, isolated_staff_file, showrunner_relationship,
)
from scripts.production import fake_unit_host
from scripts.production.fake_unit_host import HostedUnit
from scripts.herdr import fake_herdr
from scripts.herdr import herdr
from scripts.production import stall_watch
from scripts.production.update_registration import STALL_WATCH_INTERVAL_MINUTES
from scripts.message import rca, sessions
from scripts.whoami import account, usage_store
from scripts.production.cli_fixture import invoke_cli
from scripts.lib.conf_fixture import write_session_retries_fixture
from scripts.lint.memory_test_support import write_config_fixture, write_private_build_roots


SCRIPT = Path(__file__).with_name("stall_watch.py")
START = int(datetime(2026, 10, 6, 12, 0, tzinfo=ZoneInfo("America/Los_Angeles")).timestamp())
CHECKPOINT_TICK_SECONDS = STALL_WATCH_INTERVAL_MINUTES * 60
PANE = "Ready for the next step.\n"
EDIT_PROMPT = ("— holding: waiting on the seats\n\n Edit file\n scripts/herdr/panes.py\n"
               + " Do you want to make this edit to panes.py?\n ❯ 1. Yes\n   2. No\n")
BASH_PROMPT = (" Bash command\n\n   sed -n '5,$p' /tmp/saved.txt\n   Read lines 5 to the end of a saved output\n\n"
               + " Do you want to proceed?\n ❯ 1. Yes\n   3. No, and tell Claude what to do differently (esc)\n")
AUTO_DENY_NOTICE = (" ⚠ Claude Code will automatically deny this request in 0:41, to avoid blocking progress on an"
                    + " unattended session.\n")
AUTO_DENY_PROMPT = (" Bash command\n\n   sed -n '5,$p' /tmp/saved.txt\n   Read lines 5 to the end of a saved output\n"
                    + AUTO_DENY_NOTICE + "\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n")

TOP_PRIORITY_COMMAND = ("~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py "
                        + 'top-priority --id L1 --user-words "Set top priority"')

# Claude Code 2.1.296 shows the description first, then the command, then the warning, each wrapped to the pane.
SAVED = "/home/natepiano/.claude1/projects/-home-natepiano-rust-cargo-liner-style-types/3d951fc8/tool-results"
OUTSIDE_PROMPT = (" Bash command\n\n   Write the 212 enrolled state; confirm the prompt names\n   the worktree\n"
                  + "   printf '{\"kind\":\"enrolled\"}' > /tmp/claude/unit/state.json; rm -f\n"
                  + f"   {SAVED}/b1e4yc8b9.txt\n\n"
                  + "   rm -f deletes a path that resolves to\n"
                  + f"   {SAVED.replace('.claude1', '.claude')}/b1e4yc8b9.txt, which is outside the\n"
                  + "   allowed working directories.\n\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n")
# Claude Code 2.1.357, one screen for each width of the pane. Each width shows a different last line.
CLAUDE_PROMPT_160 = """────────────────────────────────────────────────────────────────────────────────
 Bash command
 Push the branch

╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
 │ git push
╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌

 Do you want to proceed?
 ❯ 1. Yes
   2. Yes, and don't ask again for git push commands in /home/natepiano/worktrees/claude/phases/worktree
   3. Yes, and switch to auto mode · auto mode handles these prompts for you
   4. No

 tab to amend · ctrl+x r to report unwanted prompt · esc to cancel
"""
CLAUDE_PROMPT_50 = """──────────────────────────────────────────────────
 Bash command
 Push the branch

╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
 │ git push
╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌

 Do you want to proceed?
 ❯ 1. Yes
   2. Yes, and don't ask again for git push
      commands in
      /home/natepiano/worktrees/claude/phases/wor
      ktree
   3. Yes, and switch to auto mode · auto mode
      handles these prompts for you
   4. No

 tab to amend · esc to cancel
"""
CLAUDE_PROMPT_24 = """────────────────────────
 Bash command
 Push the branch

╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
 │ git push
╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌

 Do you want to proceed?
 ❯ 1. Yes
   2. Yes, and switch
      to auto mode ·
      auto mode handles
      these prompts
      for you
   3. No

 tab t… · esc to cancel
"""
CLAUDE_CREATE_PROMPT = """────────────────────────────────────────────────────────────────────────────────
 Create file
 notes.txt

╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
  1 one
╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌

 Do you want to create notes.txt?
 ❯ 1. Yes
   2. Yes, and switch to accept edits (auto-approve file edits and common file commands) for this session (shift+tab)
   3. No

 tab to amend · ctrl+x r to report unwanted prompt · esc to cancel
"""
CLAUDE_FOOTER = "tab to amend · ctrl+x r to report unwanted prompt · esc to cancel"
# A full-screen view scrolled up: old transcript and the new messages bar, with the dialog out of view.
SCROLLED_VIEW = ("● The gate run is green on the tip.\n\n● — holding: waiting on the affected gate\n\n"
                 + "                               120 new messages\n")
DELETE_CALL = {"command": f"rm -f {SAVED}/b1e4yc8b9.txt",
               "description": "Write the 212 enrolled state; confirm the prompt names the worktree"}

DELETE_REQUEST = "delete its saved tool output b1e4yc8b9.txt, which is outside its allowed folders"
def host_prompt_key(member: str) -> str:
    return f"stall-watch:prompt:{member}:host:{stall_watch.machine_name()}"


# The unit alert and its retirement use the same host key.
PROMPT_KEY = host_prompt_key(fixture_runtime_id("stall-unit:unit-one"))
RETIRE = {"command": "retire", "to": "user", "from": "stall-watch", "key": PROMPT_KEY}


def unit_session(name: str) -> str:
    """The private Claude backend identity for this unit."""
    return fixture_runtime_id("stall-unit:" + name)


def tool_call(name: str, arguments: dict[str, str], at: float, call_id: str = "toolu_1") -> str:
    """A transcript's assistant entry that makes one tool call, as Claude Code writes it."""
    stamp = datetime.fromtimestamp(at, ZoneInfo("UTC")).isoformat().replace("+00:00", "Z")
    return json.dumps({"type": "assistant", "timestamp": stamp, "message": {"content": [
        {"type": "tool_use", "id": call_id, "name": name, "input": arguments}]}}) + "\n"


def tool_result(call_id: str = "toolu_1") -> str:
    return json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": call_id}]}}) + "\n"


def rejected_tool(path: Path, call_id: str = "toolu_priority") -> None:
    with path.open("a") as transcript:
        _ = transcript.write(json.dumps({"type": "user", "toolDenialKind": "user-rejected", "toolDenialBeforeRun": True,
                                         "message": {"content": [
                                             {"type": "tool_result", "tool_use_id": call_id, "is_error": True},
                                         ]}}) + "\n")


def executable(path: Path, source: str) -> None:
    _ = path.write_text(source)
    path.chmod(0o755)


# A marked worker is python, not sleep: the Mac hides a system binary's environment from ps.
MARKED_SLEEPER = [sys.executable, "-c", f"import time; time.sleep({TEST_HANG_GUARD_SECS})"]

WATCH_DEFAULTS = r"""sender_batch_seconds=90
sender_cleanup_seconds=2
delivery_reserve_seconds=10
prompt_grace_seconds=120
idle.restart_age_seconds=3600
idle.bumps_per_pass=5
login_limit_pattern=Login reached its time limit
paused_status_pattern=\bpaus(?:e[ds]?|ing)\b
external_wait_pattern=\b(?:wait(?:ing)?|held|holding|blocked)\b.*?\b(?:on|for)\s+(?:the\s+)?(?P<owner>.+)
external_owner_pattern=^(?:(?:showrunner|user|owner|someone|somebody|session)|unit(?!\s+tests?\b)|(?:another|other|a)\s+(?:unit|session)|[\w.-]+-unit|(?:session|codex):[\w-]+(?:\.[\w-]+)*)(?![\w-]|\.\w)
holding_party_pattern=(?<![\w-])(?<!\w\.)(?:(?:showrunner|user|you|your)|(?:another|other|a)\s+(?:unit|session)|[\w.-]+-unit|(?:session|codex):[\w-]+(?:\.[\w-]+)*)(?![\w-]|\.\w)
"""

SESSION_LOOKUP = """import json, os, pathlib, sys
records = [json.loads(path.read_text()) for path in pathlib.Path(os.environ['NOTIFIER_SESSIONS_DIR']).glob('*.json')]
command, target = sys.argv[1:]
errors = json.loads(os.environ.get('STALL_TEST_SESSION_ERRORS', '[]'))
overrides = json.loads(os.environ.get('STALL_TEST_SESSION_OVERRIDES', '{}'))
if command == 'socket' and target in errors:
    raise SystemExit(3)
if command == 'id' and os.environ.get('STALL_TEST_ID_ERROR'):
    print('sessions: one or more registry files could not be read', file=sys.stderr)
    raise SystemExit(3)
if command == 'socket' and target in overrides:
    print(overrides[target])
    raise SystemExit(0)
for record in records:
    if not record['running']:
        continue
    if command == 'socket' and target in (record['name'], 'session:' + record['sessionId']):
        print(record['messagingSocketPath'])
        raise SystemExit(0)
    if command == 'id' and target == str(record['pid']):
        print(record['sessionId'])
        raise SystemExit(0)
raise SystemExit(1)
"""
SESSION_LOOKUP_CODE = compile(SESSION_LOOKUP, "fixture/sessions.py", "exec")


SENDER = """#!/usr/bin/env python3
import json, os, socket, sys
args = sys.argv[1:]
retire = args[:1] == ['retire']
record = {name: args[args.index('--' + name) + 1] for name in ('to', 'from', 'key', 'text', 'text-id', 'need')
          if '--' + name in args}
if retire:
    record['command'] = 'retire'
if '--value' in args:
    record['values'] = dict(args[i + 1].split('=', 1) for i, arg in enumerate(args) if arg == '--value')
checkpoint = record.get('key', '').startswith('stall-watch:checkpoint:')
if checkpoint:
    record['once-per-key'] = str('--once-per-key' in args)
line = (repr(record) + '\\n').encode()
fd = os.open(os.environ['STALL_TEST_SEND_LOG'], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
os.write(fd, line)
os.close(fd)
if barrier := os.environ.get('STALL_TEST_SEND_BARRIER'):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(float(os.environ['STALL_TEST_HANG_GUARD_SECS']))
        peer.connect(barrier)
        if peer.recv(1) != b'+':
            raise SystemExit('send barrier closed before all senders arrived')
with open(os.environ['STALL_TEST_FAIL_FILE']) as targets:
    fail = json.load(targets)
# A failed retire is send.py's FAILED, exit 3; "retire" in the fail list fails only retires.
if retire:
    raise SystemExit(3 if 'retire' in fail else 0)
if record['to'] in fail:
    raise SystemExit(1)
if checkpoint:
    print(os.environ.get('STALL_TEST_CHECKPOINT_SEND_REPLY', 'SENT: fixture accepted'))
    raise SystemExit(int(os.environ.get('STALL_TEST_CHECKPOINT_SEND_STATUS', '0')))
if reply := os.environ.get('STALL_TEST_NOTICE_SEND_REPLY'):
    print(reply)
    raise SystemExit(int(os.environ['STALL_TEST_NOTICE_SEND_STATUS']))
"""
SENDER_CODE = compile(SENDER, "fixture/send.py", "exec")


@dataclass(frozen=True)
class FixtureProcessExit:
    """The output of a fixture command that completes at launch."""
    args: list[str]
    returncode: int = 0
    output: str = ""
    errors: str = ""

    def communicate(self, *, timeout: float | None = None) -> tuple[str, str]:
        del timeout
        return self.output, self.errors


def stop_child(child: subprocess.Popen[bytes]) -> None:
    if child.stdin is not None:
        child.stdin.close()
    child.terminate()
    try:
        _ = child.wait(timeout=TEST_HANG_GUARD_SECS)
    except subprocess.TimeoutExpired:
        child.kill()
        _ = child.wait(timeout=TEST_HANG_GUARD_SECS)


def setUpModule() -> None:
    """The times these tests expect are Pacific; the user's zone setting must not change them."""
    unittest.enterModuleContext(mock.patch.dict(os.environ, {"USER_ZONE": "America/Los_Angeles"}))


class StallWatchFixture(unittest.TestCase):
    listener_root: ClassVar[Path]
    listeners: ClassVar[dict[Path, ManagedProcess[bytes]]]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.listener_root = Path(cls.enterClassContext(short_socket_directory("sw-peer-")))
        cls.listeners = {}

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root: Path = Path()
        self.watches: dict[str, stall_watch.WatchedUnit] = {}
        self.bin: Path = Path()
        self.notifier: Path = Path()
        self.sessions: Path = Path()
        self.sessions_script: Path = Path()
        self.config: Path = Path()
        self.projects: Path = Path()
        self.state: Path = Path()
        self.ps_file: Path = Path()
        self.send_log: Path = Path()
        self.rca_log: Path = Path()
        self.fail_file: Path = Path()
        self.environment: dict[str, str] = {}
        self.panes: dict[str, dict[str, str | int]] = {}
        self.process_rows: list[str] = []
        self.children: list[subprocess.Popen[bytes]] = []
        self.unit_count: int = 0
        self.hosted: list[tuple[HostedUnit, int]] = []
        # The retired units and the state mark on a unit's herdr pane, where a test sets one.
        self.retired: set[str] = set()
        self.states: dict[str, str] = {}
        self.run_records: dict[str, list[dict[str, object]]] = {}
        self.unheld_runs: set[str] = set()
        self.director_overrides: dict[str, str] = {}
        self.priority_delivery_hook: Callable[[list[str]], None] | None = None

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(shared_socket_directory()))
        write_session_retries_fixture(self.root)
        _ = cast(object, self.enterContext(mock.patch.multiple(
            unit_runs, RUN_ROOT=self.root / "held", FORMER_RUN_ROOT=self.root / "former-held")))
        configuration = {
            "build_targets": "targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n",
            "production": "# range: 0..\nprompt_alert_seconds=60\n",
            "rca": "# range: 0.001..\nsend_seconds=300\n",
            "staff": ("# range: 0.001..\noperation_lock_seconds=30\n# range: 0.001..\nremote_seconds=20\n"
                      + "# range: 1..\ndelivery_receipt_days=7\n"
                      + f"producer_workspace=producers\nproducer_folder_root={self.root / 'producers'}\n"),
            "shutdown": "# range: 5e-324..\nstart_seconds=20\n# range: 5e-324..\nstay_seconds=10\n",
        }
        for name, contents in configuration.items():
            _ = (self.root / f"{name}.conf").write_text(contents)
        build_settings = self.root / "build_folders.conf"
        _ = write_config_fixture(build_settings)
        write_private_build_roots(build_settings, self.root / "build")
        self.checkpoint_send_settings()
        self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(self.root)}))
        self.environment["HERDR_PANE_RECORD_DIR"] = str(self.root / "pane-records")
        self.enterContext(isolated_staff_file(self.root / "staff.json", self.environment))
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.notifier = self.root / "notifier"
        self.notifier.mkdir()
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.sessions_script = self.root / "sessions.py"
        _ = self.sessions_script.write_text(SESSION_LOOKUP)
        self.projects = self.root / "projects"
        self.projects.mkdir()
        self.state = self.root / "stall-state"
        self.ps_file = self.root / "ps.txt"
        self.send_log = self.root / "sends.txt"
        self.rca_log = self.root / "rca-sends.jsonl"
        self.fail_file = self.root / "fail-targets.json"
        _ = self.fail_file.write_text("[]")
        _ = self.watch_settings()
        _ = write_config_fixture(self.root / "user_zone.conf")
        self.config = self.root / "showrunners.conf"
        self.configure({"showrunner": ["unit-one"]})
        self.addCleanup(self.close_processes)
        # Shell builtins print the rows; a cat child would double the starts for each snapshot.
        executable(self.bin / "ps", "#!/bin/sh\nwhile IFS= read -r row; do printf '%s\\n' \"$row\"; done < \"$STALL_TEST_PS_FILE\"\n")
        executable(self.bin / "send.py", SENDER)
        # rca.py's own sends: the owner message and its reminder.
        executable(self.bin / "rca-send.py", """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
record = {name: args[args.index('--' + name) + 1] for name in ('to', 'from', 'key', 'text') if '--' + name in args}
with open(os.environ['STALL_TEST_RCA_LOG'], 'a') as log:
    log.write(json.dumps(record) + '\\n')
""")
        inherited = ("PATH", "TMPDIR", "LANG", "LC_ALL", "USER_ZONE", "CLAUDE_PYTHON", "PYTHONPATH",
                     "PYTHONPYCACHEPREFIX", "PYTHONDONTWRITEBYTECODE", "CONF_READ_LOG",
                     "BUILDLOG_DIR", "BUILDLOG_LIVE_MEMORY_TRIPWIRE")
        self.environment = {
            **{name: os.environ[name] for name in inherited if name in os.environ},
            **{name: value for name, value in self.environment.items() if not name.startswith("GIT_")},
            "CONF_DIR": str(self.root),
            "CODEX_HOME": str(self.root / "codex"),
            "HOME": str(self.root),
            "PATH": f"{self.bin}:{os.environ.get('PATH', '')}",
            "NOTIFIER_STATE_DIR": str(self.notifier),
            "HERDR_PANE_RECORD_DIR": str(self.root / "pane-records"),
            "UNIT_HISTORY_DIR": str(self.root / "history"),
            "NOTIFIER_SESSIONS_DIR": str(self.sessions),
            "SHOWRUNNERS_SESSIONS": str(self.sessions_script),
            "STALL_WATCH_STATE_DIR": str(self.state),
            "BUILD_HOLD_DIR": str(self.root / "build-holders"),
            "STALL_WATCH_SESSIONS": str(self.sessions_script),
            "STALL_WATCH_PROJECTS_DIR": str(self.projects),
            "STALL_WATCH_PS": "ps",
            "STALL_WATCH_SEND": str(self.bin / "send.py"),
            "STALL_TEST_PS_FILE": str(self.ps_file),
            "STALL_TEST_SEND_LOG": str(self.send_log),
            "XDG_STATE_HOME": str(self.root / "state"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "RCA_SEND": str(self.bin / "rca-send.py"),
            "STALL_TEST_RCA_LOG": str(self.rca_log),
            "STALL_TEST_FAIL_FILE": str(self.fail_file),
            "STALL_TEST_HANG_GUARD_SECS": str(TEST_HANG_GUARD_SECS),
            "HERDR_BIN": str(SCRIPT.parents[1] / "herdr/fake_herdr.py"),
            "HERDR_PROC": str(self.root / "proc"),
            "HERDR_PLATFORM": "linux",
            # herdr reads a Mac process's marks with the real ps; the fake one answers only the watcher's list.
            "HERDR_PS": shutil.which("ps") or "ps",
            "FAKE_HERDR_LOG": str(self.root / "herdr.log"),
            "FAKE_HERDR_RESPONSES": str(self.root / "herdr-responses.json"),
        }
        _ = (self.root / "herdr-responses.json").write_text(json.dumps({
            "default": {"code": 0, "stdout": '{"sessions": []}'}}))
        _ = self.record_session(os.getpid(), "54c9fdb8-6dfc-55dd-8242-a523c2e9f81f", "showrunner")
        _ = self.record_session(os.getpid() + 1_000_000, "fault-id", "natedev")
        _ = self.unit("unit-one")

    def watch_settings(self, **values: str) -> Path:
        """Write the test settings and replace any earlier overrides."""
        path = self.root / "stall_watch.conf"
        overrides = {"prompt_grace_seconds": "0", **values}
        _ = write_config_fixture(path, WATCH_DEFAULTS + "".join(f"{key}={value}\n" for key, value in overrides.items()))
        return path

    def write_grace_fault(self, setting: str) -> None:
        config = self.watch_settings(prompt_grace_seconds="invalid")
        if setting == "missing":
            _ = config.write_text(config.read_text().replace("prompt_grace_seconds=invalid\n", ""))

    def configure(self, runners: dict[str, list[str]], *, stall_minutes: int = 5) -> None:
        """Give each showrunner an update timer, a production doc and staff rows for its units. Use the staff name."""
        _ = self.config.write_text((f"""# range: 0..
threshold_percent=1
# range: 0..
stall_minutes={stall_minutes}
faults_to=showrunner-faults
always=quota-notices
"""))
        for session, units in runners.items():
            parent = showrunner_relationship(session)
            live_units = [unit for unit in units if unit not in self.retired]
            rows = [fixture_member("unit", name=unit, parent=parent.id,
                                   runtime_id=unit_session(unit), worktree=staff.PresentWorktree(
                                       local_machine(), self.root / "worktrees" / unit)) for unit in live_units]
            intended = {row.id for row in rows}
            with mock.patch.object(stall_watch, "STATE_DIR", self.state):
                self.watches.update((unit, stall_watch.watched_staff_unit(session, unit, row))
                                    for unit, row in zip(live_units, rows))
            for row in staff.snapshot().find(kind="unit", parent=parent.id):
                if row.id not in intended:
                    _ = staff.set_worktree(row.id, staff.RemovedWorktree(
                        local_machine(), Path(f"/tmp/no-worktree-of-{row.name}")), expected=row.worktree)
            # A showrunner is recorded by its update timer alone, addressed to its Claude session id.
            self.production(session, tuple(units), doc=self.root / f"{session}-production.md")
            _ = (self.root / f"{session}-production.md").write_text("- **User zone:** America/Los_Angeles\n")

    def close_processes(self) -> None:
        for child in self.children:
            stop_child(child)

    def record_session(self, pid: int, session_id: str, name: str, *, running: bool = True) -> Path:
        path = self.root / f"{session_id}.sock"
        record = {"pid": pid, "procStart": sessions.process_start(pid), "sessionId": session_id, "name": name,
                  "messagingSocketPath": str(path), "updatedAt": START, "running": running}
        _ = (self.sessions / f"{pid}.json").write_text(json.dumps(record))
        return path

    def production(self, production_name: str, units: tuple[str, ...], *, doc: Path) -> None:
        owner = showrunner_relationship(production_name)
        owner = staff.set_doc(owner.id, staff.LiveDoc(local_machine(), doc))
        directory = self.notifier / f"showrunner-{owner.id}"
        directory.mkdir(exist_ok=True)
        prompt = directory / "prompt"
        _ = prompt.write_text("Run `zsh ~/.claude/scripts/production/unit_status.sh /tmp/status "
                              + f"America/Los_Angeles {' '.join(units)} | cut -c1-400`.\n")
        check = f"CHECK=zsh /scripts/production/production_check.sh {owner.id}\n"
        _ = (directory / "conf").write_text(f"TARGET=session:{owner.id}\nPROMPT_FILE={prompt}\n{check}")

    def unit_listener(self, peer_path: Path) -> ManagedProcess[bytes]:
        # Each unit needs a distinct PID. The listener closes each connection and keeps no session state.
        child = self.listeners.get(peer_path)
        if child is not None:
            if child.poll() is None and peer_path.is_socket():
                return child
            peer_path.unlink(missing_ok=True)
        # The class owns the stdin pipe. EOF stops the listener even if the test process exits.
        source = """import os, select, socket, sys
path = sys.argv[1]
with socket.socket(socket.AF_UNIX) as sock:
    sock.bind(path)
    try:
        sock.listen(128)
        print('listening', flush=True)
        while True:
            readable, _, _ = select.select([sock, sys.stdin], [], [])
            if sock not in readable or sys.stdin in readable:
                break
            connection, _ = sock.accept()
            connection.close()
    finally:
        os.unlink(path)
"""
        child = self.enterClassContext(launch([sys.executable, "-c", source, str(peer_path)],
                                        env=self.environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL))
        assert child.stdout is not None
        with child.stdout:
            self.assertEqual(child.stdout.readline(), b"listening\n")
        self.listeners[peer_path] = child
        return child

    def unit(self, name: str) -> tuple[int, Path]:
        socket_path = self.root / f"{unit_session(name)}.sock"
        peer_path = self.listener_root / f"peer-{self.unit_count}"
        pid = self.unit_listener(peer_path).pid
        self.unit_count += 1
        socket_path.symlink_to(peer_path)
        pane_pid = 10_000 + len(self.panes)
        self.process_rows += [f"{pane_pid} 1 herdr pane", f"{pid} {pane_pid} claude --remote-control other-name"]
        pane_id = len(self.panes) + 1
        self.panes[name] = {"pane": PANE, "id": pane_id, "pid": pid, "name": "showrunner", "label": f"label-of-{name}"}
        _ = self.record_session(pid, unit_session(name), "different-remote-name")
        record_path = self.sessions / f"{pid}.json"
        record = cast(dict[str, object], json.loads(record_path.read_text()))
        _ = record_path.write_text(json.dumps({**record, "tmux": ""}))
        transcript = self.projects / "project" / f"{unit_session(name)}.jsonl"
        transcript.parent.mkdir(exist_ok=True)
        _ = transcript.write_text("{}\n")
        os.utime(transcript, (START - 3600, START - 3600))
        return pid, socket_path

    @property
    def unit_one_pid(self) -> int:
        return int(self.panes["unit-one"]["pid"])

    def write_panes(self) -> None:
        units = [
            HostedUnit(str(data.get("session", "agents")), f"w{data['id']}:p1",
                       {"CODEX_THREAD_ID": unit_session(name)}, str(data["pane"]),
                       str(data.get("agent_status", "idle")), label=str(data["label"]))
            for name, data in self.panes.items()]
        hosted = [(unit, int(data["pid"])) for unit, data in zip(units, self.panes.values(), strict=True)]
        if hosted == self.hosted:
            return
        fake_unit_host.write(self.environment, units)
        # Supply the workspace field required by the shared pane snapshot parser.
        responses_path = Path(self.environment["FAKE_HERDR_RESPONSES"])
        responses = cast(dict[str, dict[str, object]], json.loads(responses_path.read_text()))
        proved = {(unit.session, unit.pane) for unit, fields in zip(units, self.panes.values(), strict=True)
                  if fields.get("proved_input")}
        for session in {unit.session for unit in units}:
            response = responses[f"--session {session} pane list"]
            payload = cast(dict[str, dict[str, list[dict[str, object]]]], json.loads(cast(str, response["stdout"])))
            for pane in payload["result"]["panes"]:
                pane["workspace_id"] = "w1"
                if (session, pane["pane_id"]) in proved:
                    pane["terminal_id"] = "fixture-" + str(pane["pane_id"])
            response["stdout"] = json.dumps(payload)
        for unit in units:
            if (unit.session, unit.pane) in proved:
                prefix = f"--session {unit.session} pane read {unit.pane}"
                responses[f"{prefix} --source visible --format ansi"] = {"code": 0, "stdout": unit.screen}
                recent = f"{prefix} --source recent-unwrapped --lines"
                plain = herdr.plain_screen(unit.screen)
                responses[f"{recent} 400"] = {"code": 0, "stdout": plain}
                responses[f"{recent} {stall_watch.PROMPT_LINES}"] = {"code": 0, "stdout": plain}
                responses[f"{recent} {stall_watch.PROMPT_LINES} --format ansi"] = {"code": 0, "stdout": unit.screen}
                physical = f"{prefix} --source recent --lines {stall_watch.PROMPT_LINES}"
                responses[physical] = {"code": 0, "stdout": plain}
        _ = responses_path.write_text(json.dumps(responses))
        for unit, pid in hosted:
            fake_unit_host.place_process(self.environment, pid, unit.pane, session=unit.session,
                                         exec_shell=(unit.session, unit.pane) not in proved)
        self.hosted = hosted

    def tick(self, at: float, *, real_ps: bool = False, subprocess_cli: bool = False) -> subprocess.CompletedProcess[str]:
        _ = self.ps_file.write_text("\n".join(self.process_rows) + "\n")
        self.write_panes()
        self.write_run_records()
        return self.run_tick(at, real_ps=real_ps, subprocess_cli=subprocess_cli)

    def write_run_records(self) -> None:
        """Publish the staff and history evidence for this pass."""
        runs = self.root / "history/runs"
        runs.mkdir(parents=True, exist_ok=True)
        records: dict[str, list[dict[str, object]]] = {}
        for name in self.panes:
            state = self.states.get(name, "") or "running"
            if state == "standing-by":
                continue
            records[name] = [
                {"event_type": "run_started", "run_started_at": 1.0,
                 "working_dir": str(Path(f"/tmp/no-worktree-of-{name}").resolve()),
                 "main_agent": {"session_id": unit_session(name)}},
                *([{"event_type": "run_finished"}] if state == "run-finished" else [])]
        records.update(self.run_records)
        histories = {runs / f"{name}.jsonl": events for name, events in records.items()}
        for history in runs.iterdir():
            if history not in histories:
                history.unlink()
        for history, events in sorted(histories.items()):
            name = history.stem
            contents = "".join(json.dumps(event) + "\n" for event in events).encode()
            if not history.exists() or history.read_bytes() != contents:
                _ = history.write_bytes(contents)
            if name in self.unheld_runs:
                continue
            folder = self.root / "held" / name
            folder.mkdir(parents=True, exist_ok=True)
            first = events[0] if events else {}
            main_agent = first.get("main_agent", {})
            session = self.director_overrides.get(name, unit_session(name))
            if name not in self.director_overrides and isinstance(main_agent, dict):
                candidate = cast(dict[str, object], main_agent).get("session_id")
                if isinstance(candidate, str):
                    session = candidate
            membership = staff.local_snapshot()
            owner = membership.by_current_session(session)
            run_state: dict[str, object] = {"history_file": str(history)}
            if owner is not None and isinstance(owner.parent, staff.ReportsTo):
                parent = membership.by_id(owner.parent.id)
                assert parent is not None
                run_state[unit_runs.OWNER_FIELD] = owner.id
            _ = (folder / unit_runs.STATE_FILE).write_text(json.dumps(run_state))
            if owner is not None:
                if any(event.get("event_type") == "run_finished" for event in events):
                    if isinstance(owner.run, staff.OpenRun):
                        _ = staff.clear_run(owner.id, folder)
                elif owner.run != staff.OpenRun(folder):
                    _ = staff.set_run(owner.id, staff.OpenRun(folder))

    def run_tick(self, at: float, *, real_ps: bool, subprocess_cli: bool) -> subprocess.CompletedProcess[str]:
        environment = {**self.environment, "STALL_WATCH_NOW_EPOCH": str(at)}
        if subprocess_cli:
            checkout = SCRIPT.resolve().parents[2]
            wrapper = """import runpy, sys
from pathlib import Path
from scripts.lib import unit_runs
unit_runs.RUN_ROOT = Path(sys.argv[1])
unit_runs.FORMER_RUN_ROOT = Path(sys.argv[2])
script = Path(sys.argv[3]).resolve()
runpy.run_path(str(script), run_name='__main__')
"""
            return subprocess.run([str(checkout / "scripts/lib/py"), "-c", wrapper, str(self.root / "held"),
                                   str(self.root / "former-held"), str(SCRIPT)], env=environment,
                                  cwd=checkout, capture_output=True, text=True,
                                  check=False, timeout=TEST_HANG_GUARD_SECS)
        # Keep pane_reader.run_program, its sanitized environment, and every parser.
        # Only the recording fake's interpreter startup is removed.
        real_run = subprocess.run
        real_start = cast(Callable[..., subprocess.Popen[str]], subprocess.Popen)
        session_module = ModuleType("stall_watch_fixture_sessions")
        session_module.__file__ = str(self.sessions_script)

        def sessions_main() -> int:
            exec(SESSION_LOOKUP_CODE, {})
            return 0

        def start(command: list[str], *arguments: object,
                  **options: object) -> subprocess.Popen[str] | ManagedProcess[str] | FixtureProcessExit:
            if command == ["ps", "-eo", "pid=,ppid=,args="]:
                if real_ps:
                    self.assertIs(options["start_new_session"], True)
                    return self.enterContext(launch(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
                return FixtureProcessExit(command, output=self.ps_file.read_text())
            if command[:3] == [sys.executable, str(SCRIPT.resolve()), "checkpoint-pass"]:
                errors = io.StringIO()
                with redirect_stderr(errors):
                    stall_watch.checkpoint_pass(command[3])
                return FixtureProcessExit(command, errors=errors.getvalue())
            if command[:2] == [sys.executable, str(self.bin / "send.py")] and "STALL_TEST_SEND_BARRIER" not in environment:
                if self.priority_delivery_hook is not None and "--urgent" in command:
                    self.priority_delivery_hook(command[2:])
                output = io.StringIO()
                with mock.patch.object(sys, "argv", command[1:]), redirect_stdout(output):
                    try:
                        exec(SENDER_CODE, {})
                    except SystemExit as result:
                        status = result.code if isinstance(result.code, int) else int(result.code is not None)
                    else:
                        status = 0
                return FixtureProcessExit(command, status, output.getvalue())
            return real_start(command, *arguments, **options)

        def run(command: list[str], *, capture_output: bool, text: bool, check: bool,
                timeout: float | None = None, env: dict[str, str] | None = None,
                input: str | None = None) -> subprocess.CompletedProcess[str]:
            if command[0] == self.environment["HERDR_BIN"]:
                self.assertTrue(capture_output and text)
                self.assertFalse(check)
                self.assertIsNotNone(env, "herdr must pass its sanitized environment")
                assert env is not None
                for key in ("FAKE_HERDR_LOG", "FAKE_HERDR_RESPONSES", "HERDR_PROC"):
                    self.assertEqual(env.get(key), os.environ.get(key))
                stdout, stderr = io.StringIO(), io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    status = fake_herdr.main(command[1:])
                return subprocess.CompletedProcess(command, status, stdout.getvalue(), stderr.getvalue())
            if command[:2] == [sys.executable, str(self.sessions_script)] and current_thread() is main_thread():
                return invoke_cli(session_module, sessions_main, command[2:],
                                  dict(os.environ) if env is None else env, Path.cwd())
            if command[:2] == [sys.executable, str(self.bin / "send.py")] and "STALL_TEST_SEND_BARRIER" not in environment:
                process = start(command)
                assert isinstance(process, FixtureProcessExit)
                return subprocess.CompletedProcess(command, process.returncode, process.output, process.errors)
            return real_run(command, capture_output=capture_output, text=text, check=check,
                            timeout=timeout, env=env, input=input)

        with (mock.patch.object(subprocess, "run", run),
              mock.patch.object(subprocess, "Popen", start),
              mock.patch.object(account, "process_config_dir",
                                return_value=account.ConfiguredClaudeFolder(self.root / ".claude")),
              mock.patch.object(usage_store, "store_file", return_value=self.root / "usage.json"),
              mock.patch.multiple(stall_watch, STATE_DIR=self.state,
                                  PROJECTS_DIR=self.projects, SESSIONS=self.sessions_script,
                                  SEND=self.bin / "send.py", PS="ps"),
              mock.patch.multiple(rca, STATE=self.root / "state/message/rca",
                                  SEND=self.bin / "rca-send.py", PROJECTS=self.root / ".claude/projects")):
            return invoke_cli(stall_watch, stall_watch.main, [], environment, self.root, production_state=True)

    def stop_unit(self) -> Path:
        """Stop the fixture's unit through the real cancellation boundary; return its isolated launch file."""
        from scripts.agents import stop_resume
        from scripts.agents import pane_record
        with (mock.patch.object(pane_record, "RECORD_DIR", self.root / "launches"),
              mock.patch("scripts.production.stall_watch.STATE_DIR", self.state),
              mock.patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning("204f532d-a97a-59e7-a6a7-caf86af3f5ee"))):
            launch = pane_record.launch("w1:p1", "204f532d-a97a-59e7-a6a7-caf86af3f5ee", str(self.root),
                {('' + 'SHOWRUNNER_' + 'UNIT'): "showrunner", ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "unit-one"}, ["claude", "-n", "unit-one"])
            pane_record.write("agents", launch)
            self.assertIsInstance(stop_resume.stop("204f532d-a97a-59e7-a6a7-caf86af3f5ee"), stop_resume.NotRunning)
            return pane_record.record_path("agents")

    def prompt_notices(self) -> list[dict[str, str]]:
        return [item for item in self.sent() if ":owner:" in item.get("key", "")]

    def prompt_followups(self) -> list[dict[str, str]]:
        """Alert, retire and idle effects after the separately checked owner notice."""
        return [item for item in self.sent() if ":owner:" not in item.get("key", "")]

    def last_alert_values(self) -> dict[str, str]:
        """Owner and alert subprocesses may finish in either order."""
        return cast(dict[str, str], cast(object, next(item["values"] for item in reversed(self.sent())
                                                     if "values" in item)))

    def tell_prompt_owner(self, at: float) -> None:
        before = len(self.prompt_notices())
        self.assertEqual(self.tick(at).returncode, 0)
        notices = self.prompt_notices()
        self.assertEqual(len(notices), before + 1)
        self.assertEqual(notices[-1]["to"], f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}")
        self.assertIn("unit-one on ", notices[-1]["text"])
        self.assertIn("waits at a permission prompt:", notices[-1]["text"])

    def sent(self) -> list[dict[str, str]]:
        if not self.send_log.exists():
            return []
        return [ast.literal_eval(line) for line in self.send_log.read_text().splitlines()]

    def checkpoint_send_settings(self, *, batch_bytes: int = 32768, timeout: int = 40) -> None:
        _ = (self.root / "send.conf").write_text(
            f"# whole: 1..1048576\ndirector_batch_bytes={batch_bytes}\n"
            + f"# range: 0.001..\ndelivery_timeout={timeout}\n# range: 0.001..\ncheck_timeout=20\n")

    def prompt_state(self) -> Path:
        return self.watches["unit-one"].prompt_path

    def showrunner_pane(self, name: str, *, parent: str = "") -> staff.StaffRow:
        """Use the existing pane fixture with a showrunner staff row."""
        self.states["unit-one"] = "run-finished"
        _ = self.unit(name)
        return fixture_member("showrunner", name=name, runtime_id=unit_session(name),
                              parent=showrunner_relationship(parent).id if parent else staff.StaffRoot())
