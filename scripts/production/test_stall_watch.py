"""Stall watcher tests with isolated notifier, sessions, processes and relays."""

from __future__ import annotations

import ast
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import fcntl
import hashlib
import io
from contextlib import ExitStack, redirect_stderr, redirect_stdout, suppress
import json
import os
import select
import signal
import shutil
import socket
import subprocess
import sys
import time
from time import monotonic as wall_monotonic
import unittest
from threading import current_thread, main_thread
from types import ModuleType
from unittest import mock
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from typing import cast, override
from zoneinfo import ZoneInfo

from scripts.agents import detached_run_process, detached_run_record, detached_runs, remote
from scripts.build_hold.build_hold_test_support import write_holder
from scripts.buildlog.test_holds import write_mac_block
from scripts.lib import unit_runs
from scripts.lib.main_push_lock import merge_lock
from scripts.lib.test_models_registry import write_registry
from scripts.lib.process_supervisor import ManagedProcess, launch
from scripts.lib.socket_test_support import short_socket_directory
from scripts.lib.test_hang_guard import LauncherHangGuard, TEST_HANG_GUARD_SECS


from scripts.production import showrunners, staff
from scripts.agents.remote import local_machine
from scripts.production.staff_test_support import (fixture_member, fixture_runtime_id, isolated_staff_file,
                                                  showrunner_relationship, unit_membership)
from scripts.production import fake_unit_host
from scripts.production.fake_unit_host import HostedUnit
from scripts.herdr import fake_herdr
from scripts.herdr import pane_reader, herdr, worker_panes
from scripts.production import checkpoint_store, land_runs, stall_watch, stranded_checkpoints
from scripts.production.session_pane import HerdrFailure, read_place, agent_status
from scripts.production.update_registration import STALL_WATCH_INTERVAL_MINUTES
from scripts.hooks import context_usage
from scripts.message import rca, sessions
from scripts.notify import push_texts, pushover
from scripts.whoami import account, usage_store
from scripts.whoami.agent_accounts import UsageReadOutcome
from scripts.production.cli_fixture import invoke_cli
from scripts.production.test_showrunners import stalled_session_reader
from scripts.agents import pane_record
from scripts.production import session_staff, unit_lookup
from scripts.lib import conf_reads
from scripts.lib.conf_fixture import write_session_retries_fixture
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, copy_config_file_fixture, write_config_fixture
from scripts.worktree import worktree_records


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


class StallWatchTests(unittest.TestCase):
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
        self.root = Path(self.enterContext(short_socket_directory("sw-")))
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

    def test_prompt_alert_seconds_reads_changed_config(self) -> None:
        path = self.root / "production.conf"
        self.environment["CONF_DIR"] = str(self.root)
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        _ = path.write_text("# range: 0..\nprompt_alert_seconds=120\n")
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 60).returncode, 0)
        self.assertEqual(self.sent(), [])
        _ = path.write_text("# range: 0..\nprompt_alert_seconds=30\n")
        self.assertEqual(self.tick(START + 61).returncode, 0)
        self.assertTrue(any(item.get("to") == "user" for item in self.sent()))

    def test_migration_retries_interrupted_move_and_preserves_cancellation(self) -> None:
        row = unit_membership("showrunner", "unit-one")
        self.state.mkdir()
        digest = hashlib.sha256(b"showrunner\0unit-one").hexdigest()
        stretch = self.state / f"{digest}.json"
        _ = stretch.write_text('{"since": 17}\n')
        generation_marks = {
            self.state / f"{row.id}.1.json": '{"since": 17}\n',
            self.state / f"{row.id}.2.json": '{"since": 42}\n',
        }
        for path, content in generation_marks.items():
            _ = path.write_text(content)
        source = self.state / f"{digest}.prompt.json"
        old_key = "stall-watch:prompt:showrunner:unit-one"
        prompt = stall_watch.PromptWait(session_id=unit_session("unit-one"), created=START,
            key=old_key, since=START - 90, alerted=True, tool="tool", retiring=False)
        stall_watch.save_prompt(source, prompt)
        replace = Path.replace

        def interrupt_prompt_move(path: Path, target: Path) -> Path:
            if path == source:
                raise OSError("interrupted")
            return replace(path, target)

        with (mock.patch.multiple(stall_watch, STATE_DIR=self.state),
              mock.patch.object(subprocess, "run") as send):
            with (mock.patch.object(Path, "replace", interrupt_prompt_move),
                  self.assertRaisesRegex(OSError, "interrupted")):
                _ = stall_watch.migrate_staff_ids()
            target = self.state / f"{row.id}.prompt.json"
            self.assertTrue(source.exists())
            self.assertEqual(stall_watch.saved_prompt(source), prompt)
            self.assertEqual(stall_watch.migrate_staff_ids(), 0)
            self.assertFalse(source.exists())
            self.assertEqual(stall_watch.saved_prompt(target), prompt)
            before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in self.state.iterdir()}
            self.assertEqual(stall_watch.migrate_staff_ids(), 0)
            send.assert_not_called()
            self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns)
                              for path in self.state.iterdir()}, before)
            self.assertEqual((self.state / f"{row.id}.json").read_text(), '{"since": 17}\n')
            self.assertEqual({path: path.read_text() for path in generation_marks}, generation_marks)
            watch = stall_watch.watched_staff_unit("showrunner", "unit-one", row)
            self.assertIsNotNone(stall_watch.end_prompt(watch))
            retire = stall_watch.end_prompt(watch)
            assert retire is not None
            self.assertIn(old_key, retire.command)

    def test_migration_preserves_a_current_unit_alert_under_its_old_key(self) -> None:
        row = unit_membership("showrunner", "unit-one")
        old_key = f"stall-watch:prompt:{row.id}"
        self.environment["USER_ZONE"] = "America/Los_Angeles"
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        with mock.patch.object(stall_watch, "prompt_key", return_value=old_key):
            for offset in (0, 60):
                result = self.tick(START + offset)
                self.assertEqual(result.returncode, 0, result.stderr)
        before = self.prompt_state().read_bytes()
        deliveries = self.sent()
        values = self.last_alert_values()
        self.assertEqual((values["request"], values["since"]), ("edit panes.py", "12:00 PDT"))
        with (mock.patch.object(stall_watch, "STATE_DIR", self.state),
              mock.patch.object(subprocess, "run") as send):
            self.assertEqual(stall_watch.migrate_staff_ids(), 0)
            send.assert_not_called()
        self.assertEqual(self.prompt_state().read_bytes(), before)
        self.assertEqual(self.sent(), deliveries)
        self.assertEqual(self.prompt_followups()[0]["key"], old_key)

    def test_migration_lists_an_unmatched_file(self) -> None:
        self.state.mkdir()
        orphan = self.state / "unknown.json"
        _ = orphan.write_text("{}\n")
        errors = io.StringIO()
        with mock.patch.object(stall_watch, "STATE_DIR", self.state), redirect_stderr(errors):
            self.assertEqual(stall_watch.migrate_staff_ids(), 1)
        self.assertIn(str(orphan), errors.getvalue())
        self.assertEqual(orphan.read_text(), "{}\n")

    def test_migration_recognizes_a_current_showrunner_prompt_file(self) -> None:
        row = self.showrunner_pane("builds")
        self.state.mkdir()
        path = self.state / f"{row.id}.prompt.json"
        stall_watch.save_prompt(path, stall_watch.PromptWait(
            session_id=row.current_session, created=START, key=host_prompt_key(row.id),
            since=START, alerted=True, tool="", retiring=False))
        before = path.read_bytes()
        errors = io.StringIO()
        with mock.patch.object(stall_watch, "STATE_DIR", self.state), redirect_stderr(errors):
            self.assertEqual(stall_watch.migrate_staff_ids(), 0)
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(path.read_bytes(), before)

    def test_store_keys_survive_a_rename_and_transfer(self) -> None:
        row = unit_membership("showrunner", "unit-one")
        parent = showrunner_relationship("receiver")
        with mock.patch.object(stall_watch, "STATE_DIR", self.state):
            watch = stall_watch.watched_staff_unit("showrunner", "unit-one", row)
            before = (watch.stretch_path, watch.prompt_path, PROMPT_KEY)
            _ = staff.rename(row.id, "renamed")
            moved = staff.move(row.id, staff.ReportsTo(parent.id))
            watch = stall_watch.watched_staff_unit("receiver", "renamed", moved)
            self.assertEqual((watch.stretch_path, watch.prompt_path, watch.prompt_key), before)

    def test_legacy_unit_with_a_codex_pane_is_skipped_before_staff_row_lookup(self) -> None:
        live = unit_membership("showrunner", "codex-control")
        live = staff.rename(live.id, "i1716-codex-control")
        for name, native in ((live.name, live.current_session), ("i1716-unlisted", unit_session("unlisted"))):
            with self.subTest(name=name):
                pane = session_staff.LabeledSession(
                    name, session_staff.ClaudeNotRunning(), herdr.HerdrPlace("agents", "w1:p3"),
                    process=session_staff.ProvedCodexPaneProcess(456, "codex"),
                    identity=session_staff.LiveSession(native),
                )
                observed = session_staff.LabeledProductions({"showrunner": {pane.unit: pane}})
                self.assertEqual(observed.checked_unit("showrunner", pane.unit), session_staff.ProvedLiveUnit(pane))
                with (mock.patch.object(session_staff, "group_labeled_sessions", return_value=observed),
                      mock.patch.object(unit_lookup, "unit_row", wraps=unit_lookup.unit_row) as lookup):
                    result = self.tick(START)
                self.assertEqual(result.returncode, 0, result.stderr)
                lookup.assert_not_called()
        self.assertEqual(self.sent(), [])

    def test_showrunner_alert_route_uses_the_stored_kind(self) -> None:
        live = replace(showrunner_relationship("route-live"), name="i1716-route-live")
        test = replace(live, id=staff.StaffId(str(uuid4())), current_session=staff.StaffId(str(uuid4())),
                       kind="test_showrunner", name="fixture-test-route",
                       ownership=staff.RecordedOwnership(1, "codex", local_machine()))
        record = staff.StaffSnapshot((live, test))
        for name, expected in ((live.name, "/fixture.sock"), (test.name, f"staff:{test.id}"),
                               ("i1716-missing", "/fixture.sock")):
            with self.subTest(name=name):
                configured = showrunners.Showrunner(session="", name=name, socket="/fixture.sock", zone="UTC", doc="")
                route = stall_watch._showrunner_route(configured, record)  # pyright: ignore[reportPrivateUsage]
                self.assertEqual(route, expected)

    def test_a_new_owner_starts_an_idle_stretch_without_the_old_owner_marks(self) -> None:
        _ = copy_config_file_fixture(SCRIPT.parents[2] / "config/machines.conf", self.root / "machines.conf")
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        parent = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        row = fixture_member("test_unit", name=f"{prefix}-unit", parent=parent.id)
        before = datetime.fromtimestamp(START, ZoneInfo("UTC"))
        row = staff.publish_owner(row, row.current_session, "claude", local_machine(), started_at=before)
        self.state.mkdir(exist_ok=True)
        with mock.patch.object(stall_watch, "STATE_DIR", self.state):
            watch = stall_watch.watched_staff_unit(parent.name, row.name, row)
            stall_watch.save_stretch(watch.stretch_path, stall_watch.Stretch(
                pane_hash="unchanged", since=START, bump_sent=True, tell_sent=True, reported_status="idle"))
            successor = staff.publish_owner(row, staff.native_id(fixture_runtime_id(f"{prefix}-successor")),
                                            "codex", local_machine(), started_at=before)
            next_watch = stall_watch.watched_staff_unit(parent.name, row.name, successor)
            stretch = stall_watch.read_stretch(next_watch.stretch_path, "unchanged", START + 30)
            stall_watch.save_stretch(next_watch.stretch_path, stretch)
            self.assertFalse(watch.stretch_path.exists())
        self.assertEqual(stretch["since"], START + 30)
        self.assertFalse(stretch["bump_sent"])
        self.assertFalse(stretch["tell_sent"])

    def test_save_stretch_continues_after_an_old_generation_file_cannot_be_removed(self) -> None:
        blocked = self.root / "owner.1.json"
        obsolete = self.root / "owner.2.json"
        current = self.root / "owner.3.json"
        blocked.touch()
        obsolete.touch()
        stretch = stall_watch.Stretch(pane_hash="idle", since=START, bump_sent=False, tell_sent=False, reported_status="")
        unlink = Path.unlink

        def remove(path: Path, *, missing_ok: bool = False) -> None:
            if path == blocked:
                raise PermissionError("fixture cannot remove the file")
            unlink(path, missing_ok=missing_ok)

        errors = io.StringIO()
        with (mock.patch.object(Path, "glob", return_value=iter((blocked, obsolete))),
              mock.patch.object(Path, "unlink", autospec=True, side_effect=remove), redirect_stderr(errors)):
            stall_watch.save_stretch(current, stretch)
        self.assertEqual(json.loads(current.read_text()), stretch)
        self.assertTrue(blocked.exists())
        self.assertFalse(obsolete.exists())
        self.assertIn(str(blocked), errors.getvalue())
        self.assertIn("fixture cannot remove the file", errors.getvalue())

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

    def configure_registered(self, runners: dict[str, list[tuple[str, str]]],
                             *, stall_minutes: int = 5) -> None:
        """As `configure`, and each unit's run records say the state given."""
        for units in runners.values():
            self.states.update(dict(units))
        self.configure({session: [unit for unit, _ in units] for session, units in runners.items()},
                       stall_minutes=stall_minutes)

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
        source = """import os, select, socket, sys, time
path = sys.argv[1]
deadline = float(sys.argv[2])
with socket.socket(socket.AF_UNIX) as sock:
    sock.bind(path)
    try:
        sock.listen(128)
        print('listening', flush=True)
        while (remaining := deadline - time.monotonic()) > 0:
            readable, _, _ = select.select([sock, sys.stdin], [], [], remaining)
            if sock not in readable or sys.stdin in readable:
                break
            connection, _ = sock.accept()
            connection.close()
    finally:
        os.unlink(path)
"""
        deadline = wall_monotonic() + TEST_HANG_GUARD_SECS
        child = self.enterContext(launch([sys.executable, "-c", source, str(peer_path), str(deadline)],
                                        env=self.environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL))
        assert child.stdout is not None
        with child.stdout:
            self.assertEqual(child.stdout.readline(), b"listening\n")
        return child

    def unit(self, name: str) -> tuple[int, Path]:
        socket_path = self.root / f"{unit_session(name)}.sock"
        peer_path = self.root / f"peer-{self.unit_count}"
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

    def owner_messages(self) -> list[dict[str, str]]:
        """RCA owner deliveries have completed when tick returns."""
        return ([cast(dict[str, str], json.loads(line)) for line in self.rca_log.read_text().splitlines()]
                if self.rca_log.exists() else [])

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

    def open_checkpoint(self, at: float = START - 900) -> checkpoint_store.Checkpoint:
        _ = self.enterContext(mock.patch.object(stall_watch, "OWNER_MACHINE", local_machine()))
        checkout = self.root / "worktrees" / "unit-one"
        checkout.mkdir(parents=True, exist_ok=True)
        git_environment = fixture_git_environment(self.root)
        _ = subprocess.run(["git", "-C", str(checkout), "init", "-q", "-b", "main"],
                           env=git_environment, capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        main = commit_repository(checkout, "Main", allow_empty=True, env=git_environment)
        for args in (("remote", "add", "origin", "."), ("checkout", "-qb", "checkpoint"),
                     ("update-ref", "refs/remotes/origin/main", main)):
            _ = subprocess.run(["git", "-C", str(checkout), *args], env=git_environment, capture_output=True,
                               check=True, timeout=TEST_HANG_GUARD_SECS)
        commit = commit_repository(checkout, "Checkpoint", allow_empty=True, env=git_environment)
        gate = self.root / "gate"
        gate.mkdir()
        _ = (gate / "land_queue.json").write_text("[]")
        self.environment["GATE_STATE_DIR"] = str(gate)
        owner = unit_membership("showrunner", "unit-one")
        record = checkpoint_store.Checkpoint(owner.id, "delivery", commit, at, checkout, "delivery-event")
        self.assertTrue(checkpoint_store.save(self.state, record))
        return record

    def checkpoint_main(self, checkout: Path, commit: str) -> None:
        _ = subprocess.run(["git", "-C", str(checkout), "update-ref", "refs/heads/main", commit],
                           env=fixture_git_environment(self.root), capture_output=True, text=True, check=True,
                           timeout=TEST_HANG_GUARD_SECS)

    def checkpoint_records(self) -> list[checkpoint_store.Checkpoint]:
        records, problems = checkpoint_store.read_all(self.state)
        self.assertEqual(problems, [])
        return records

    def checkpoint_stall_seconds(self) -> float:
        return showrunners.load_settings_from(self.config)["stall_minutes"] * 60

    def checkpoint_notices(self) -> list[dict[str, str]]:
        return [item for item in self.sent() if item["key"].startswith("stall-watch:checkpoint:")]

    def check_checkpoint_tick(self, now: float) -> None:
        result = self.tick(now)
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def save_checkpoint_gate(self, folder: Path, unit_id: str, name: str, started: float, end: float,
                             *, stamped: bool = False) -> None:
        runs = folder / detached_runs.DETACHED_RUNS_DIR
        runs.mkdir(parents=True, exist_ok=True)
        run_id = f"{name}@{unit_id}"
        log = runs / f"{run_id}.log"
        _ = log.write_text("Gate output\n")
        os.utime(log, (end, end))
        gate: detached_run_record.RunRecord = {
            "run_id": run_id, "status": "running", "session_dir": str(folder), "worker": "director",
            "staff_id": unit_id, "label": "gate", "command": ["scripts/lib/py", "scripts/production/gate.py"],
            "log": str(log), "started_at": started, "pid": 0, "director_dir": str(folder), "done_message_file": "",
        }
        if stamped:
            gate["status"] = "finished"
            gate["finished_at"] = datetime.fromtimestamp(end, ZoneInfo("UTC")).isoformat(timespec="microseconds")
        _ = (runs / f"{run_id}.json").write_text(json.dumps(gate))

    def checkpoint_send_settings(self, *, batch_bytes: int = 32768, timeout: int = 40) -> None:
        _ = (self.root / "send.conf").write_text(
            f"# whole: 1..1048576\ndirector_batch_bytes={batch_bytes}\n"
            + f"# range: 0.001..\ndelivery_timeout={timeout}\n# range: 0.001..\ncheck_timeout=20\n")

    def test_checkpoint_notice_waits_during_twenty_minutes_of_gate_work(self) -> None:
        record = self.open_checkpoint(START)
        stall = int(self.checkpoint_stall_seconds())
        live = detached_runs.GateActivity(live=True)
        with mock.patch.object(detached_runs, "unit_gate_activity", return_value=live) as activity:
            self.check_checkpoint_tick(START + stall)
            activity.assert_not_called()
            last_tick = START + 20 * 60
            for now in range(START + stall + CHECKPOINT_TICK_SECONDS, last_tick + 1, CHECKPOINT_TICK_SECONDS):
                self.check_checkpoint_tick(now)
                self.assertEqual(self.checkpoint_notices(), [])
            activity.assert_called_with(record.unit_id)
        self.assertEqual(self.checkpoint_records(), [record._replace(gate_seen=last_tick, gate_active=True)])

    def test_checkpoint_notice_waits_from_the_saved_gate_finish(self) -> None:
        record = self.open_checkpoint(START)
        stall = self.checkpoint_stall_seconds()
        interval = CHECKPOINT_TICK_SECONDS
        finished = START + 3 * interval / 2
        first_due = START + stall + 2 * interval
        with mock.patch.object(detached_runs, "unit_gate_activity",
                               return_value=detached_runs.GateActivity(finished_at=finished)):
            self.check_checkpoint_tick(first_due - interval)
            self.assertEqual(self.checkpoint_records(), [record._replace(gate_seen=finished)])
            self.check_checkpoint_tick(first_due)
            self.assertEqual(self.checkpoint_notices(), [])
            self.check_checkpoint_tick(first_due + interval)
        notices = self.checkpoint_notices()
        self.assertEqual(len(notices), 1)
        self.assertIn("from 2026-10-06 12:00 PDT", notices[0]["text"])
        self.assertEqual(self.checkpoint_records()[0].reported, first_due + interval)

    def test_checkpoint_notice_survives_an_unreadable_gate_record(self) -> None:
        record = self.open_checkpoint(START)
        folder = self.root / "gate-runs"
        runs = folder / detached_runs.DETACHED_RUNS_DIR
        runs.mkdir(parents=True)
        damaged = runs / f"damaged@{record.unit_id}.json"
        _ = damaged.write_text("[]\n")
        due = START + self.checkpoint_stall_seconds()
        interval = CHECKPOINT_TICK_SECONDS
        diagnostic = f"stall-watch: checkpoint: {damaged}: worker state unreadable: expected a JSON object"
        with mock.patch.object(detached_runs, "director_run_folder", return_value=folder):
            self.check_checkpoint_tick(due)
            first = self.tick(due + interval)
            self.assertEqual((first.returncode, first.stderr.splitlines()), (0, [diagnostic]))
            self.assertEqual(self.checkpoint_notices(), [])
            second = self.tick(due + 2 * interval)
            self.assertEqual((second.returncode, second.stderr.splitlines()), (0, [diagnostic]))
        self.assertEqual(len(self.checkpoint_notices()), 1)
        self.assertEqual(self.checkpoint_records()[0].reported, due + 2 * interval)

    def test_checkpoint_notice_waits_until_overlapping_gates_end(self) -> None:
        record = self.open_checkpoint(START)
        stall = self.checkpoint_stall_seconds()
        interval = CHECKPOINT_TICK_SECONDS
        detected = START + stall + 3 * interval
        ended = record._replace(gate_seen=detected)
        folder = self.root / "gate-runs"
        self.save_checkpoint_gate(folder, record.unit_id, "stamped", START, detected - 3 * interval / 2, stamped=True)
        self.save_checkpoint_gate(folder, record.unit_id, "unstamped", START + interval, detected - interval / 2)
        with mock.patch.object(detached_runs, "unit_gate_activity", return_value=detached_runs.GateActivity(live=True)):
            self.check_checkpoint_tick(detected - 2 * interval)
        live, = self.checkpoint_records()
        self.assertEqual(stall_watch.checkpoint_gate_observation(live, detached_runs.GateActivity(), detected), ended)
        with mock.patch.object(detached_runs, "director_run_folder", return_value=folder):
            self.check_checkpoint_tick(detected)
            self.assertEqual(self.checkpoint_records(), [ended])
            self.check_checkpoint_tick(detected + stall)
            self.check_checkpoint_tick(detected + stall + interval)
            self.assertEqual(self.checkpoint_notices(), [])
            self.check_checkpoint_tick(detected + stall + 2 * interval)
        self.assertEqual(len(self.checkpoint_notices()), 1)
        self.assertEqual(self.checkpoint_records()[0].reported, detected + stall + 2 * interval)

    def test_first_gate_check_uses_the_log_time_of_a_dead_gate(self) -> None:
        record = self.open_checkpoint(START)
        stall = self.checkpoint_stall_seconds()
        interval = CHECKPOINT_TICK_SECONDS
        finished = START + 3 * interval / 2
        first_due = START + stall + 2 * interval
        folder = self.root / "gate-runs"
        self.save_checkpoint_gate(folder, record.unit_id, "unstamped", START - interval, finished)
        with mock.patch.object(detached_runs, "director_run_folder", return_value=folder):
            self.check_checkpoint_tick(first_due - interval)
            self.assertEqual(self.checkpoint_records(), [record._replace(gate_seen=finished)])
            self.check_checkpoint_tick(first_due)
            self.assertEqual(self.checkpoint_notices(), [])
            reported = first_due + interval
            self.check_checkpoint_tick(reported)
        self.assertEqual(len(self.checkpoint_notices()), 1)
        saved, = self.checkpoint_records()
        self.assertEqual((saved.gate_seen, saved.reported), (finished, reported))

    def test_checkpoint_notice_keeps_its_time_after_an_earlier_dead_gate(self) -> None:
        interval = CHECKPOINT_TICK_SECONDS
        first = self.open_checkpoint(START)
        later = first._replace(phase="later", event_id="later-event", time=START + 2 * interval)
        self.assertTrue(checkpoint_store.save(self.state, later))
        finished = START + interval
        due = finished + self.checkpoint_stall_seconds() + interval
        folder = self.root / "gate-runs"
        self.save_checkpoint_gate(folder, first.unit_id, "unstamped", START - interval, finished)
        with mock.patch.object(detached_runs, "director_run_folder", return_value=folder):
            self.check_checkpoint_tick(due - interval)
            self.assertCountEqual(self.checkpoint_records(), [first._replace(gate_seen=finished), later])
            self.check_checkpoint_tick(due)
            self.assertEqual(self.checkpoint_notices(), [])
            self.check_checkpoint_tick(due + interval)
            observed = {record.phase: record for record in self.checkpoint_records()}
            self.assertEqual(observed[first.phase].reported, due + interval)
            self.assertIsNone(observed[later.phase].reported)
            self.check_checkpoint_tick(due + 2 * interval)
        self.assertEqual(len(self.checkpoint_notices()), 2)
        observed = {record.phase: record for record in self.checkpoint_records()}
        self.assertIsNone(observed[later.phase].gate_seen)
        self.assertEqual(observed[later.phase].reported, due + 2 * interval)

    def test_checkpoint_fetches_only_when_ready_and_sends_one_group(self) -> None:
        self.configure({"showrunner": ["unit-one"]}, stall_minutes=10)
        record = self.open_checkpoint(START - 510)
        second = record._replace(phase="second", event_id="second-event")
        reported = record._replace(phase="reported", event_id="reported-event", reported=START - 60)
        self.assertTrue(checkpoint_store.update(self.state, record, None))
        history = self.root / "history"
        runs = history / "runs"
        runs.mkdir(parents=True)
        start = {"event_type": "run_started", unit_runs.OWNER_FIELD: record.unit_id}
        events = [{"event_type": "checkpoint", "phase_id": item.phase, "checkpoint_commit": item.commit,
                   "timestamp_epoch": item.time, "event_id": item.event_id, "checkpoint_repository": str(item.repository)}
                  for item in (record, second)]
        _ = (runs / "run.jsonl").write_text("".join(json.dumps(row) + "\n" for row in (start, *events)))
        with (mock.patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(history)}), redirect_stdout(io.StringIO())):
            self.assertEqual(stranded_checkpoints.seed(self.state), 0)
        self.assertCountEqual(self.checkpoint_records(), (record, second))
        self.assertTrue(checkpoint_store.save(self.state, reported))
        with mock.patch.object(stranded_checkpoints, "refresh_main", wraps=stranded_checkpoints.refresh_main) as fetch:
            for at in (START, START + 60, START + 120):
                result = self.tick(at)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
            fetch.assert_not_called()
            self.assertEqual(self.sent(), [])
            self.environment["STALL_TEST_CHECKPOINT_SEND_REPLY"] = "REFUSED: fixture refused"
            self.environment["STALL_TEST_CHECKPOINT_SEND_STATUS"] = "2"
            result = self.tick(START + 180)
            self.assertIn("fixture refused", result.stderr)
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(sum(item.reported is not None for item in self.checkpoint_records()), 1)
            del self.environment["STALL_TEST_CHECKPOINT_SEND_REPLY"]
            del self.environment["STALL_TEST_CHECKPOINT_SEND_STATUS"]
            result = self.tick(START + 240)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(self.sent()[0]["text"], self.sent()[1]["text"])
            self.assertIn("unit-one phase delivery", self.sent()[1]["text"])
            self.assertIn("unit-one phase second", self.sent()[1]["text"])
            self.assertNotIn("phase reported", self.sent()[1]["text"])
            result = self.tick(START + 300)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertEqual(fetch.call_count, 2)
        self.assertEqual(len(self.sent()), 2)
        self.assertCountEqual([item.reported for item in self.checkpoint_records()], [START - 60, START + 240, START + 240])

    def test_checkpoint_waits_for_a_carrier_in_the_line_to_leave(self) -> None:
        record = self.open_checkpoint()
        carrier = commit_repository(record.repository, "Carrier", allow_empty=True,
                                    env=fixture_git_environment(self.root))
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        main = subprocess.check_output(["git", "-C", str(record.repository), "rev-parse", "main"],
                                       text=True, timeout=TEST_HANG_GUARD_SECS).strip()
        unrelated = {"commits": [main], "batch": ""}
        _ = line.write_text(json.dumps([unrelated, {"commits": [carrier], "batch": ""}]))
        for at in (START, START + 60):
            result = self.tick(at)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.sent(), [])
        self.assertIsNone(self.checkpoint_records()[0].reported)
        _ = line.write_text(json.dumps([unrelated]))
        result = self.tick(START + 120)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(self.checkpoint_records()[0].reported, START + 120)

    def test_checkpoint_waits_for_a_readable_merge_line_on_natedev(self) -> None:
        record = self.open_checkpoint()
        later_commit = commit_repository(record.repository, "Unmerged checkpoint", allow_empty=True,
                                         env=fixture_git_environment(self.root))
        later = record._replace(phase="later", commit=later_commit, event_id="later-event")
        self.assertTrue(checkpoint_store.save(self.state, later))
        self.checkpoint_main(record.repository, record.commit)
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        line.unlink()
        self.assertEqual(self.tick(START).returncode, 0)
        with mock.patch.object(stranded_checkpoints, "refresh_main", side_effect=AssertionError("fetched main")):
            result = self.tick(START + 60)
            self.assertEqual(result.returncode, 0)
            self.assertIn("merge line unavailable", result.stderr)
            _ = line.write_text("{")
            result = self.tick(START + 120)
            self.assertEqual(result.returncode, 0)
            self.assertIn("Expecting", result.stderr)
        self.assertCountEqual([item.event_id for item in self.checkpoint_records()], [record.event_id, later.event_id])
        self.assertEqual(self.sent(), [])
        _ = line.write_text("[]")
        result = self.tick(START + 180)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(len(self.sent()), 1)
        pending, = self.checkpoint_records()
        self.assertEqual(pending.event_id, later.event_id)

    def test_mac_skips_the_checkpoint_pass(self) -> None:
        with (mock.patch.object(remote, "local_machine", return_value="mac"),
              mock.patch.object(stall_watch, "run_checkpoint_pass") as run):
            stall_watch.checkpoint_tick(START, deadline=time.monotonic() + TEST_HANG_GUARD_SECS)
        run.assert_not_called()

    def test_retired_checkpoint_notifies_the_repository_showrunner_once(self) -> None:
        original = self.open_checkpoint()
        self.assertTrue(checkpoint_store.update(self.state, original, None))
        retired = original._replace(unit_id="00000000-0000-0000-0000-000000000009")
        self.assertTrue(checkpoint_store.save(self.state, retired))
        with (mock.patch.object(stall_watch, "read_production", return_value=mock.Mock(checkout=retired.repository)),
              mock.patch.object(stranded_checkpoints, "refresh_main", wraps=stranded_checkpoints.refresh_main) as fetch):
            for at in (START, START + 60, START + 120):
                result = self.tick(at)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
        fetch.assert_called_once()
        notice, = self.sent()
        self.assertIn(retired.unit_id, notice["text"])
        self.assertEqual(notice["to"], f"uds:{self.root / (showrunner_relationship('showrunner').current_session + '.sock')}")
        record, = self.checkpoint_records()
        self.assertEqual(record.reported, START + 60)

    def test_retired_checkpoint_notifies_each_repository_showrunner(self) -> None:
        self.configure({"showrunner": ["unit-one"], "second": []})
        second = showrunner_relationship("second")
        second_socket = self.record_session(os.getpid() + 1_000_001, second.current_session, second.name)
        original = self.open_checkpoint()
        self.assertTrue(checkpoint_store.update(self.state, original, None))
        retired = original._replace(unit_id="00000000-0000-0000-0000-000000000009")
        self.assertTrue(checkpoint_store.save(self.state, retired))
        with (mock.patch.object(stall_watch, "read_production", return_value=mock.Mock(checkout=retired.repository)),
              mock.patch.object(stranded_checkpoints, "refresh_main", wraps=stranded_checkpoints.refresh_main) as fetch):
            for at in (START, START + 60, START + 120):
                result = self.tick(at)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
        fetch.assert_called_once()
        notices = self.sent()
        self.assertCountEqual([notice["to"] for notice in notices], [
            f"uds:{self.root / (showrunner_relationship('showrunner').current_session + '.sock')}",
            f"uds:{second_socket}",
        ])
        self.assertEqual(len({notice["key"] for notice in notices}), 2)
        self.assertTrue(all(retired.unit_id in notice["text"] for notice in notices))
        record, = self.checkpoint_records()
        self.assertEqual(record.reported, START + 60)

    def test_shared_checkpoint_completes_when_one_owner_has_no_route(self) -> None:
        self.configure({"showrunner": ["unit-one"], "unrouted": []})
        original = self.open_checkpoint()
        self.assertTrue(checkpoint_store.update(self.state, original, None))
        retired = original._replace(unit_id="retired")
        self.assertTrue(checkpoint_store.save(self.state, retired))
        owner = showrunner_relationship("showrunner").id
        recipient = stall_watch.CheckpointRecipient(f"staff:{owner}", ZoneInfo("UTC"))
        with (mock.patch.object(stall_watch, "read_production", return_value=mock.Mock(checkout=retired.repository)),
              mock.patch.object(stall_watch, "checkpoint_routes", return_value={owner: recipient}),
              mock.patch.object(stranded_checkpoints, "refresh_main", wraps=stranded_checkpoints.refresh_main) as fetch):
            errors: list[str] = []
            for at in (START, START + 60, START + 120):
                result = self.tick(at)
                self.assertEqual(result.returncode, 0)
                errors.extend(result.stderr.splitlines())
        self.assertEqual(errors, ["stall-watch: checkpoint: retired: no route to unrouted"])
        fetch.assert_called_once()
        notice, = self.sent()
        self.assertEqual(notice["to"], f"staff:{owner}")
        record, = self.checkpoint_records()
        self.assertEqual(record.reported, START + 60)

    def test_checkpoint_skips_a_bad_file_and_missing_commit(self) -> None:
        record = self.open_checkpoint()
        missing = record._replace(phase="missing", commit="f" * 40, event_id="missing-event")
        self.assertTrue(checkpoint_store.save(self.state, missing))
        broken = self.state / "checkpoints" / "broken.json"
        _ = broken.write_text("{")
        self.assertEqual(self.tick(START).returncode, 0)
        result = self.tick(START + 60)
        self.assertEqual(result.returncode, 0)
        self.assertIn(str(broken), result.stderr)
        self.assertIn("missing checkpoint", result.stderr)
        notice, = self.sent()
        self.assertIn("phase delivery", notice["text"])
        self.assertNotIn("phase missing", notice["text"])

    def test_checkpoint_group_uses_the_configured_byte_limit(self) -> None:
        record = self.open_checkpoint()
        limit = 180
        self.checkpoint_send_settings(batch_bytes=limit)
        for index in range(3):
            item = record._replace(phase=f"phase-{index}-編", event_id=f"event-{index}")
            self.assertTrue(checkpoint_store.save(self.state, item))
        self.assertEqual(self.tick(START).returncode, 0)
        result = self.tick(START + 60)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        notice, = self.sent()
        self.assertLessEqual(len(notice["text"].encode()), limit)
        self.assertTrue(notice["text"].endswith("3 more checkpoints."))
        self.assertTrue(all(item.reported == START + 60 for item in self.checkpoint_records()))

    def test_checkpoint_group_sends_a_compact_notice_at_40_bytes(self) -> None:
        record = self.open_checkpoint()
        self.checkpoint_send_settings(batch_bytes=40)
        other = record._replace(phase="長い-checkpoint-phase", event_id="second")
        self.assertTrue(checkpoint_store.save(self.state, other))
        for at in (START, START + 60):
            result = self.tick(at)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        notice, = self.sent()
        self.assertLessEqual(len(notice["text"].encode()), 40)
        self.assertEqual(notice["text"], f"Checkpoint {record.commit[:9]} +1 more.")
        self.assertTrue(all(item.reported == START + 60 for item in self.checkpoint_records()))

    def test_checkpoint_pass_kills_a_child_blocked_in_a_file_read(self) -> None:
        marker = self.root / "checkpoint-read-started"
        script = """
import signal
import sys
from pathlib import Path
from scripts.production import checkpoint_store, stall_watch

marker = Path(sys.argv[1])

def blocked_read(_state_dir):
    marker.touch()
    signal.pause()
    raise AssertionError("The file read returned.")

checkpoint_store.read_all = blocked_read
sys.argv = [stall_watch.__file__, *sys.argv[2:]]
raise SystemExit(stall_watch.main())
"""
        processes: list[subprocess.Popen[str]] = []
        real_start = cast(Callable[..., subprocess.Popen[str]], subprocess.Popen)

        def start(command: list[str], *arguments: object, **options: object) -> subprocess.Popen[str]:
            self.assertEqual(command[-2], "checkpoint-pass")
            self.assertIs(options["start_new_session"], True)
            child = real_start([sys.executable, "-c", script, str(marker), *command[-2:]], *arguments, **options)
            processes.append(child)
            self.addCleanup(child.wait, timeout=TEST_HANG_GUARD_SECS)
            self.addCleanup(child.kill)
            return child

        errors = io.StringIO()
        began = time.monotonic()
        deadline = began + 5
        with (mock.patch.dict(os.environ, self.environment), redirect_stderr(errors),
              mock.patch.object(checkpoint_store, "read_all",
                                side_effect=AssertionError("The parent read the checkpoint files.")),
              mock.patch.object(subprocess, "Popen", side_effect=start)):
            stall_watch.run_checkpoint_pass(START, inspection_deadline=began + 3,
                                            deadline=deadline, cleanup_seconds=1)
        child, = processes
        self.assertTrue(marker.exists(), errors.getvalue())
        self.assertEqual(child.returncode, -signal.SIGKILL)
        self.assertIn("timeout", errors.getvalue())
        self.assertLessEqual(time.monotonic(), deadline)

    def test_checkpoint_pass_reserves_time_and_rotates_past_slow_repositories(self) -> None:
        record = self.open_checkpoint()
        for phase in ("second", "third"):
            other = record._replace(phase=phase, repository=self.root / phase, event_id=phase)
            self.assertTrue(checkpoint_store.save(self.state, other))
        self.assertEqual(self.tick(START).returncode, 0)
        order = [item.repository for item in self.checkpoint_records()]
        attempts: list[Path] = []
        now = 0.0

        def slow_fetch(repository: Path, deadline: float) -> None:
            nonlocal now
            attempts.append(repository)
            now = deadline
            raise subprocess.TimeoutExpired("git fetch", deadline)

        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(stall_watch, "STATE_DIR", self.state),
              mock.patch.object(time, "monotonic", side_effect=lambda: now),
              mock.patch.object(stranded_checkpoints, "known_tips", return_value=(record.commit,)),
              mock.patch.object(stranded_checkpoints, "refresh_main", side_effect=slow_fetch),
              redirect_stderr(io.StringIO())):
            self.assertEqual(stall_watch.checkpoint_deliveries(START + 60, 5, deadline=20), [])
            self.assertEqual(attempts, order[:2])
            self.assertEqual(stall_watch.checkpoint_deliveries(START + 120, 5, deadline=40), [])
            self.assertEqual(attempts[2:], [order[2], order[0]])

        pane_deadlines: list[float] = []
        elapsed = 0.0
        processes = stall_watch.processes
        send_all = stall_watch.send_all

        def snapshot(*, deadline: float, limits: stall_watch.SenderLimits) -> object:
            pane_deadlines.append(deadline)
            return processes(deadline=deadline, limits=limits)

        def exhaust_inspection(_work: object) -> list[stall_watch.PaneInspection]:
            nonlocal elapsed
            start.assert_not_called()
            elapsed = pane_deadlines[0]
            return []

        def exhaust_delivery(pending: list[stall_watch.Delivery], at: float, *,
                             deadline: float, limits: stall_watch.SenderLimits) -> None:
            nonlocal elapsed
            start.assert_not_called()
            self.assertEqual(deadline, 110)
            send_all(pending, at, deadline=deadline, limits=limits)
            elapsed = deadline

        with (mock.patch.object(time, "monotonic", side_effect=lambda: elapsed),
              mock.patch.object(showrunners, "monotonic", side_effect=lambda: elapsed),
              mock.patch.object(stall_watch, "processes", side_effect=snapshot),
              mock.patch.object(stall_watch, "inspection_order", side_effect=exhaust_inspection),
              mock.patch.object(stall_watch, "send_all", side_effect=exhaust_delivery),
              mock.patch.object(stranded_checkpoints, "known_tips", return_value=(record.commit,)),
              mock.patch.object(stranded_checkpoints, "refresh_main"),
              mock.patch.object(stranded_checkpoints, "contains", return_value=False),
              mock.patch.object(stall_watch, "start_checkpoint_pass", wraps=stall_watch.start_checkpoint_pass) as start):
            result = self.tick(START + 180)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(pane_deadlines, [100])
        start.assert_called_once()
        self.assertGreater(cast(float, start.call_args.kwargs["inspection_deadline"]), elapsed)
        self.assertLess(cast(float, start.call_args.kwargs["deadline"]), 120)
        self.assertEqual(len(self.sent()), 1)

    def test_checkpoint_ignores_an_unreadable_foreign_batch(self) -> None:
        record = self.open_checkpoint()
        foreign = self.root / "foreign"
        foreign.mkdir()
        _ = subprocess.run(["git", "init", "-q", str(foreign)], env=fixture_git_environment(self.root),
                           capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        rows: list[dict[str, str | list[str]]] = [
            {"destination": "foreign", "commits": [], "batch": str(self.root / "missing")},
            {"destination": "showrunner", "commits": [], "batch": str(self.root / "also-missing")},
        ]
        _ = line.write_text(json.dumps(rows))

        def production(name: str, **_options: object) -> object:
            return mock.Mock(checkout=foreign if name == "foreign" else record.repository)

        with mock.patch.object(stall_watch, "read_production", side_effect=production):
            self.assertEqual(self.tick(START).returncode, 0)
            result = self.tick(START + 60)
            self.assertIn("also-missing: cannot read merge batch", result.stderr)
            self.assertNotIn("/missing: cannot read merge batch", result.stderr)
            self.assertEqual(self.sent(), [])
            _ = line.write_text(json.dumps(rows[:1]))
            result = self.tick(START + 120)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(len(self.sent()), 1)

    def test_checkpoint_checks_a_carrier_in_the_destination_clone(self) -> None:
        record = self.open_checkpoint()
        clone = self.root / "destination"
        git_env = fixture_git_environment(self.root)
        for command in (["git", "clone", "-q", "-b", "checkpoint", str(record.repository), str(clone)],
                        ["git", "-C", str(record.repository), "remote", "set-url", "origin", str(record.repository)]):
            _ = subprocess.run(command, env=git_env, capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        carrier = commit_repository(clone, "Carrier in destination", allow_empty=True, env=git_env)
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        _ = line.write_text(json.dumps([{"destination": "showrunner", "commits": [carrier]}]))
        with mock.patch.object(stall_watch, "read_production", return_value=mock.Mock(checkout=clone)):
            self.assertEqual(self.tick(START).returncode, 0)
            result = self.tick(START + 60)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertEqual(self.sent(), [])
            self.checkpoint_main(record.repository, record.commit)
            stranded_checkpoints.refresh_main(record.repository, time.monotonic() + TEST_HANG_GUARD_SECS)
            self.assertTrue(checkpoint_store.save(self.state, record._replace(
                phase="reported", event_id="reported", reported=START)))
            _ = line.write_text("[]")
            result = self.tick(START + 120)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertEqual(self.checkpoint_records(), [])
            self.assertEqual(self.sent(), [])

    def test_checkpoint_waits_for_an_active_bump_claim(self) -> None:
        record = self.open_checkpoint()
        claim = Path(self.environment["GATE_STATE_DIR"]) / "bump-claim.json"
        _ = claim.write_text(json.dumps({"merged": False, "row": {
            "destination": "showrunner", "commits": [record.commit], "batch": "",
        }}))
        with mock.patch.object(stall_watch, "read_production", return_value=mock.Mock(checkout=record.repository)):
            for at in (START, START + 60):
                result = self.tick(at)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.sent(), [])
        claim.unlink()
        self.assertEqual(self.tick(START + 120).returncode, 0)
        self.assertEqual(len(self.sent()), 1)

    def test_checkpoint_retries_an_unconfirmed_reply_and_accepts_a_durable_handoff(self) -> None:
        record = self.open_checkpoint()
        self.assertEqual(self.tick(START).returncode, 0)
        self.environment["STALL_TEST_CHECKPOINT_SEND_REPLY"] = ""
        self.assertEqual(self.tick(START + 60).returncode, 0)
        self.assertIsNone(self.checkpoint_records()[0].reported)
        self.assertEqual(len(self.sent()), 1)

        held = record._replace(phase="held", event_id="held")
        self.assertTrue(checkpoint_store.save(self.state, held))
        self.environment["STALL_TEST_CHECKPOINT_SEND_REPLY"] = "KEPT: fixture kept"
        for at in (START + 120, START + 180):
            result = self.tick(at)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual({item.phase: item.reported for item in self.checkpoint_records()},
                         {"delivery": START + 120, "held": START + 180})

    def test_checkpoint_retries_every_group_member_after_send_times_out(self) -> None:
        record = self.open_checkpoint()
        second = record._replace(phase="second", event_id="second")
        self.assertTrue(checkpoint_store.save(self.state, second))
        identity = showrunner_relationship("showrunner").id
        recipients = {identity: stall_watch.CheckpointRecipient(f"staff:{identity}", ZoneInfo("UTC"))}
        self.checkpoint_send_settings()
        with (mock.patch.dict(os.environ, {**self.environment, "CONF_DIR": str(self.root)}),
              mock.patch.object(stall_watch, "STATE_DIR", self.state),
              mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("recipient lookup", 1)) as run,
              redirect_stderr(io.StringIO()) as errors):
            stall_watch.send_checkpoints([record, second], recipients, START,
                                         deadline=time.monotonic() + TEST_HANG_GUARD_SECS)
            self.assertIn("recipient lookup", errors.getvalue())
            self.assertCountEqual(self.checkpoint_records(), [record, second])
            run.side_effect = None
            run.return_value = subprocess.CompletedProcess([], 0, "SKIPPED: the earlier copy has durable acceptance", "")
            stall_watch.send_checkpoints([second, record], recipients, START + 60,
                                         deadline=time.monotonic() + TEST_HANG_GUARD_SECS)
            self.assertEqual(run.call_count, 2)
            first, second_call = (cast(list[str], call.args[0]) for call in run.call_args_list)
            self.assertEqual(first[first.index("--key") + 1], second_call[second_call.index("--key") + 1])
        self.assertEqual([item.reported for item in self.checkpoint_records()], [START + 60, START + 60])

    def test_checkpoint_verifies_each_group_member_before_send(self) -> None:
        record = self.open_checkpoint()
        second = record._replace(phase="second", event_id="second")
        self.assertTrue(checkpoint_store.save(self.state, second))
        self.assertEqual(self.tick(START).returncode, 0)
        update = checkpoint_store.update

        def partial(state: Path, expected: checkpoint_store.Checkpoint,
                    replacement: checkpoint_store.Checkpoint | None) -> bool:
            if expected.phase == second.phase and replacement == expected:
                raise OSError("fixture report check failed")
            return update(state, expected, replacement)

        with mock.patch.object(checkpoint_store, "update", side_effect=partial):
            self.assertIn("fixture report check failed", self.tick(START + 60).stderr)
        self.assertTrue(all(item.reported is None for item in self.checkpoint_records()))
        self.assertEqual(self.sent(), [])
        result = self.tick(START + 120)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        notice, = self.sent()
        self.assertIn("phase delivery", notice["text"])
        self.assertIn("phase second", notice["text"])
        self.assertTrue(all(item.reported == START + 120 for item in self.checkpoint_records()))

    def test_checkpoint_rechecks_the_merge_line_and_main_after_a_send_refusal(self) -> None:
        record = self.open_checkpoint()
        git_environment = fixture_git_environment(self.root)
        _ = subprocess.run(["git", "-C", str(record.repository), "checkout", "-qb", "queued", "main"],
                           env=git_environment, capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        later_commit = commit_repository(record.repository, "Queued checkpoint", allow_empty=True,
                                         env=git_environment)
        queued = record._replace(phase="queued", commit=later_commit, event_id="queued")
        self.assertTrue(checkpoint_store.save(self.state, queued))
        self.assertEqual(self.tick(START).returncode, 0)
        self.environment["STALL_TEST_CHECKPOINT_SEND_REPLY"] = "FAILED: delivery did not start. fixture refused"
        self.environment["STALL_TEST_CHECKPOINT_SEND_STATUS"] = "3"
        self.assertIn("fixture refused", self.tick(START + 60).stderr)
        self.assertTrue(all(item.reported is None for item in self.checkpoint_records()))

        self.checkpoint_main(record.repository, record.commit)
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        _ = line.write_text(json.dumps([{"destination": "showrunner", "commits": [later_commit]}]))
        with mock.patch.object(stall_watch, "read_production", return_value=mock.Mock(checkout=record.repository)):
            result = self.tick(START + 120)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(len(self.sent()), 1)
        pending, = self.checkpoint_records()
        self.assertEqual(pending.event_id, queued.event_id)
        self.assertIsNone(pending.reported)

    def test_checkpoint_names_the_first_member_and_clears_a_repeat_guard_hold(self) -> None:
        record = self.open_checkpoint()
        limit = 140
        self.checkpoint_send_settings(batch_bytes=limit)
        self.assertTrue(checkpoint_store.save(self.state, record._replace(phase="one", event_id="one")))
        self.assertEqual(self.tick(START).returncode, 0)
        self.environment["STALL_TEST_CHECKPOINT_SEND_REPLY"] = "HELD: repeat guard: copy 4 held; owner notice queued"
        self.environment["STALL_TEST_CHECKPOINT_SEND_STATUS"] = "4"
        self.assertIn("repeat guard", self.tick(START + 60).stderr)
        original, = self.sent()
        self.assertIn(record.commit, original["text"])
        self.assertTrue(original["text"].endswith("1 more checkpoints."))
        self.assertTrue(all(item.reported is None for item in self.checkpoint_records()))

        for item in self.checkpoint_records():
            self.assertTrue(checkpoint_store.update(self.state, item, None))
        for phase in ("two", "three"):
            self.assertTrue(checkpoint_store.save(self.state, record._replace(phase=phase, event_id=phase)))
        del self.environment["STALL_TEST_CHECKPOINT_SEND_REPLY"]
        del self.environment["STALL_TEST_CHECKPOINT_SEND_STATUS"]
        for at in (START + 120, START + 180):
            result = self.tick(at)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        newer = self.sent()[-1]["text"]
        self.assertNotEqual(newer, original["text"])
        self.assertIn(record.commit, newer)
        self.assertTrue(newer.endswith("1 more checkpoints."))
        self.assertLessEqual(len(newer.encode()), limit)
        self.assertTrue(all(item.reported == START + 180 for item in self.checkpoint_records()))

    def test_checkpoint_bounds_send_and_rotates_the_first_showrunner(self) -> None:
        _ = self.unit("unit-two")
        self.configure({"showrunner": ["unit-one"], "other": ["unit-two"]})
        record = self.open_checkpoint()
        other = record._replace(unit_id=unit_membership("other", "unit-two").id, event_id="other")
        self.assertTrue(checkpoint_store.save(self.state, other))
        identities = sorted(showrunner_relationship(name).id for name in ("showrunner", "other"))
        recipients = {identity: stall_watch.CheckpointRecipient(f"staff:{identity}", ZoneInfo("UTC"))
                      for identity in identities}
        self.checkpoint_send_settings(timeout=4)
        now = 0.0
        calls: list[str] = []

        def send(command: list[str], *, timeout: float, **_options: object) -> subprocess.CompletedProcess[str]:
            nonlocal now
            calls.append(command[command.index("--to") + 1])
            self.assertEqual(timeout, 4)
            if len(calls) == 1:
                self.assertTrue(all(item.reported is None for item in self.checkpoint_records()))
                now += timeout
                raise subprocess.TimeoutExpired(command, timeout)
            return subprocess.CompletedProcess(command, 0, "SENT: fixture", "")

        with (mock.patch.dict(os.environ, {**self.environment, "CONF_DIR": str(self.root)}),
              mock.patch.object(stall_watch, "STATE_DIR", self.state),
              mock.patch.object(time, "monotonic", side_effect=lambda: now),
              mock.patch.object(subprocess, "run", side_effect=send),
              redirect_stderr(io.StringIO())):
            stall_watch.send_checkpoints([record, other], recipients, START, deadline=10)
            self.assertEqual(calls, [f"staff:{identity}" for identity in identities])
            self.assertCountEqual([item.reported for item in self.checkpoint_records()], [None, START])
            fresh = [item._replace(phase="next", event_id=item.event_id + "-next") for item in (record, other)]
            for item in fresh:
                self.assertTrue(checkpoint_store.save(self.state, item))
            stall_watch.send_checkpoints(fresh, recipients, START + 60, deadline=14)
            self.assertEqual(calls[2:], [f"staff:{identity}" for identity in reversed(identities)])

    def test_checkpoint_defers_a_queue_row_with_unknown_scope(self) -> None:
        record = self.open_checkpoint()
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        _ = line.write_text(json.dumps([
            {"destination": [], "commits": ["f" * 40], "batch": ""},
            {"destination": "showrunner", "commits": [], "batch": str(self.root / "missing")},
        ]))
        with mock.patch.dict(os.environ, self.environment):
            rows = stranded_checkpoints.merge_rows().rows
        assert rows is not None
        self.assertIn("invalid destination", rows[0].problem)
        self.assertIn("cannot read merge batch", rows[1].problem)
        with mock.patch.object(stall_watch, "read_production", return_value=mock.Mock(checkout=record.repository)):
            self.assertEqual(self.tick(START).returncode, 0)
            self.assertIn("invalid destination", self.tick(START + 60).stderr)
        self.assertEqual(self.sent(), [])
        _ = line.write_text("[]")
        result = self.tick(START + 120)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(len(self.sent()), 1)

    def test_checkpoint_caches_a_destination_timeout_and_defers_every_record(self) -> None:
        record = self.open_checkpoint()
        foreign = self.root / "foreign"
        main = subprocess.check_output(["git", "-C", str(record.repository), "rev-parse", "main"],
                                       text=True, timeout=TEST_HANG_GUARD_SECS).strip()
        reported = record._replace(phase="reported", commit=main, event_id="reported", reported=START)
        self.assertTrue(checkpoint_store.save(self.state, reported))
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        _ = line.write_text(json.dumps([{"destination": "foreign", "commits": ["f" * 40]}]))
        self.assertEqual(self.tick(START).returncode, 0)
        attempts: list[Path] = []

        def timed_out(path: Path, deadline: float) -> stranded_checkpoints.Repository:
            self.assertGreater(deadline, time.monotonic())
            attempts.append(path)
            raise subprocess.TimeoutExpired("foreign identity", 1)

        with (mock.patch.object(stall_watch, "read_production", return_value=mock.Mock(checkout=foreign)),
              mock.patch.object(stranded_checkpoints, "repository_identity", side_effect=timed_out),
              mock.patch.object(stranded_checkpoints, "contains", wraps=stranded_checkpoints.contains) as contains):
            result = self.tick(START + 60)
        self.assertIn("foreign identity", result.stderr)
        self.assertEqual(attempts, [foreign])
        self.assertEqual(contains.call_count, 1)
        self.assertEqual(self.sent(), [])
        self.assertCountEqual([item.event_id for item in self.checkpoint_records()], [record.event_id, reported.event_id])

    def test_checkpoint_defers_when_an_alternate_destination_document_is_unreadable(self) -> None:
        record = self.open_checkpoint()
        clone = self.root / "alternate"
        git_env = fixture_git_environment(self.root)
        _ = subprocess.run(["git", "clone", "-q", "-b", "checkpoint", str(record.repository), str(clone)],
                           env=git_env, capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        carrier = commit_repository(clone, "Carrier in alternate destination", allow_empty=True, env=git_env)
        self.assertEqual(stranded_checkpoints.known_tips(record.repository, (carrier,),
                                                         time.monotonic() + TEST_HANG_GUARD_SECS), ())
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        _ = line.write_text(json.dumps([{"destination": "alternate", "commits": [carrier]}]))
        self.assertEqual(self.tick(START).returncode, 0)
        with mock.patch.object(stall_watch, "read_production", side_effect=OSError("fixture document unreadable")):
            result = self.tick(START + 60)
        self.assertIn("fixture document unreadable", result.stderr)
        self.assertIsNone(self.checkpoint_records()[0].reported)
        self.assertEqual(self.sent(), [])
        _ = line.write_text("[]")
        result = self.tick(START + 120)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(len(self.sent()), 1)

    def test_checkpoint_discards_a_voided_file_when_history_is_unreadable(self) -> None:
        record = self.open_checkpoint()
        event = {"phase_id": record.phase, "checkpoint_commit": record.commit, "event_id": record.event_id}

        def unreadable() -> checkpoint_store.Checkpoint | None:
            raise ValueError("fixture ledger unreadable")

        with self.assertRaisesRegex(ValueError, "fixture ledger unreadable"):
            checkpoint_store.replace_void(self.state, record.unit_id, event, unreadable)
        self.assertEqual(self.checkpoint_records(), [])
        for at in (START, START + 60):
            result = self.tick(at)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.sent(), [])
        replacement = record._replace(event_id="replacement", time=record.time + 1)
        self.assertTrue(checkpoint_store.save(self.state, replacement))
        self.assertEqual(self.checkpoint_records(), [replacement])
        for at in (START + 120, START + 180):
            result = self.tick(at)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(len(self.sent()), 1)

    def test_checkpoint_closes_a_reported_record_on_main_with_an_unreadable_batch(self) -> None:
        record = self.open_checkpoint()
        reported = record._replace(reported=START)
        self.assertTrue(checkpoint_store.update(self.state, record, reported))
        self.checkpoint_main(record.repository, record.commit)
        stranded_checkpoints.refresh_main(record.repository, time.monotonic() + TEST_HANG_GUARD_SECS)
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        _ = line.write_text(json.dumps([{"destination": "showrunner", "commits": [],
                                         "batch": str(self.root / "missing")}]))
        with (mock.patch.object(stall_watch, "read_production", return_value=mock.Mock(checkout=record.repository)),
              mock.patch.object(stranded_checkpoints, "refresh_main", side_effect=AssertionError("fetched main")),
              mock.patch.object(stranded_checkpoints, "known_tips", side_effect=AssertionError("checked queue ancestry"))):
            result = self.tick(START + 60)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.checkpoint_records(), [])
        self.assertEqual(self.sent(), [])

    def test_checkpoint_defers_every_record_during_a_direct_land(self) -> None:
        record = self.open_checkpoint()
        main, = subprocess.check_output(
            ["git", "-C", str(record.repository), "rev-parse", "main"],
            text=True, timeout=TEST_HANG_GUARD_SECS).splitlines()
        reported = record._replace(phase="reported", commit=main, event_id="reported", reported=START)
        self.assertTrue(checkpoint_store.save(self.state, reported))
        direct: land_runs.LandRecord = {"pid": 1, "start": "fixture", "commits": ["f" * 40]}
        with (mock.patch.object(land_runs, "running_land_records", return_value=(direct,)),
              mock.patch.object(stranded_checkpoints, "refresh_main", side_effect=AssertionError("fetched during land"))):
            for at in (START, START + 60):
                result = self.tick(at)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stderr.splitlines(), [
                    "stall-watch: checkpoint: an active land has no verified destination",
                ])
        self.assertEqual(self.sent(), [])
        self.assertEqual(len(self.checkpoint_records()), 2)
        result = self.tick(START + 120)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual([item.phase for item in self.checkpoint_records()], ["delivery"])

    def test_direct_land_defers_only_its_repository(self) -> None:
        record = self.open_checkpoint()
        self.checkpoint_main(record.repository, record.commit)
        stranded_checkpoints.refresh_main(record.repository, time.monotonic() + TEST_HANG_GUARD_SECS)
        closing = record._replace(phase="closing", reported=START, event_id="closing")
        self.assertTrue(checkpoint_store.save(self.state, closing))
        other = self.root / "other-checkout"
        env = fixture_git_environment(self.root)
        for command in (["git", "init", "-qb", "main", str(other)],
                        ["git", "-C", str(other), "remote", "add", "origin", "."]):
            _ = subprocess.run(command, env=env, capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        base = commit_repository(other, "Other main", allow_empty=True, env=env)
        _ = subprocess.run(["git", "-C", str(other), "switch", "-qc", "checkpoint", base],
                           env=env, capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        unrelated = record._replace(repository=other, phase="other", event_id="other",
                                     commit=commit_repository(other, "Other checkpoint", allow_empty=True, env=env))
        self.assertTrue(checkpoint_store.save(self.state, unrelated))
        with (mock.patch.dict(os.environ, self.environment), merge_lock(record.repository, "showrunner"),
              land_runs.landing(["f" * 40])):
            for at in (START, START + 60):
                result = self.tick(at)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertCountEqual([(item.phase, item.reported) for item in self.checkpoint_records()],
                                  [("closing", START), ("delivery", None), ("other", START + 60)])
        notice, = self.sent()
        self.assertIn("phase other", notice["text"])
        self.assertEqual(self.tick(START + 120).returncode, 0)
        self.assertEqual([item.phase for item in self.checkpoint_records()], ["other"])

    def test_checkpoint_checks_exact_hashes_before_loading_any_destination(self) -> None:
        record = self.open_checkpoint()
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        _ = line.write_text(json.dumps([
            {"destination": "showrunner", "commits": ["f" * 40]},
            {"destination": "another-showrunner", "commits": [record.commit]},
        ]))
        with mock.patch.object(stall_watch, "read_production", side_effect=AssertionError("loaded a destination")):
            for at in (START, START + 60):
                result = self.tick(at)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.sent(), [])
        self.assertIsNone(self.checkpoint_records()[0].reported)

    def test_checkpoint_follows_the_move_journal_before_git(self) -> None:
        record = self.open_checkpoint()
        before = record.repository
        after = self.root / "moved-checkout"
        source = worktree_records.FolderIdentity.read(before)
        _ = before.rename(after)
        move = worktree_records.WorktreeMove(before, after, "fixture", "unit-one", "unit-one",
                                             worktree_records.MoveOutput.LIVE_UNIT)
        journal = worktree_records.MoveJournal(move, source, worktree_records.FolderIdentity.read(after), "",
                                               before / ".git", (), worktree_records.MoveStage.RELOCATED)
        with mock.patch.object(worktree_records, "move_folder", return_value=self.root / "moves"):
            worktree_records.write_move(journal)
            self.checkpoint_main(after, record.commit)
            for at in (START, START + 60):
                result = self.tick(at)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.checkpoint_records(), [])
        self.assertEqual(self.sent(), [])

    def test_checkpoint_skips_fetch_while_the_merge_line_carries_it(self) -> None:
        record = self.open_checkpoint()
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        _ = line.write_text(json.dumps([{"destination": "showrunner", "commits": [record.commit]}]))
        self.assertEqual(self.tick(START).returncode, 0)
        with mock.patch.object(stranded_checkpoints, "refresh_main", side_effect=AssertionError("fetched main")):
            result = self.tick(START + 60)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.sent(), [])
        self.assertEqual(len(self.checkpoint_records()), 1)
        self.checkpoint_main(record.repository, record.commit)
        _ = line.write_text("[]")
        self.assertEqual(self.tick(START + 120).returncode, 0)
        self.assertEqual(self.checkpoint_records(), [])

    def moved_director_run(self, *, finished: bool = False) -> Path:
        """Keep stale staff and document paths while the held run uses another worktree."""
        self.states["unit-one"] = "run-finished"
        worktree = self.root / "current-worktree"
        row = next(row for row in staff.find(kind="unit") if row.current_session == unit_session("unit-one"))
        self.run_records["active-run"] = [
            {"event_type": "run_started", "run_started_at": 2.0, "working_dir": str(worktree),
             "main_agent": {"session_id": row.current_session}},
            *([{"event_type": "run_finished"}] if finished else []),
        ]
        return worktree

    def test_staff_director_in_another_worktree_is_bumped_once_per_stretch(self) -> None:
        current = self.moved_director_run()
        doc = self.root / "showrunner-production.md"
        self.assertNotIn(str(current), doc.read_text())
        row = next(row for row in staff.find(kind="unit") if row.current_session == unit_session("unit-one"))
        self.assertNotEqual(row.worktree, staff.PresentWorktree(local_machine(), current))
        self.assertEqual(self.tick(START).returncode, 0)
        result = self.tick(START + 600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})
        self.assertTrue(any("idle since" in item["text"] and "nothing running; bumped" in item["text"]
                            for item in self.sent()))
        self.assertIn("inspected showrunner/unit-one: idle bump requested", result.stdout)
        saved = {path: path.read_bytes() for path in self.state.glob("*.json")}
        again = self.tick(START + 660)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual({path: path.read_bytes() for path in self.state.glob("*.json")}, saved)

    def test_running_work_of_the_staff_director_resets_the_stretch(self) -> None:
        _ = self.moved_director_run()
        pid = int(self.panes["unit-one"]["pid"])
        self.assertEqual(self.tick(START).returncode, 0)
        self.process_rows.append(f"900001 {pid} bash compile-in-current-worktree")
        result = self.tick(START + 600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.sent(), [])
        self.assertIn("inspected showrunner/unit-one: running", result.stdout)
        saved = cast(dict[str, object], json.loads(
            self.watches["unit-one"].stretch_path.read_text()))
        self.assertEqual(saved["since"], START + 600)
        _ = self.process_rows.pop()
        self.assertEqual(self.tick(START + 601).returncode, 0)
        self.assertEqual(self.sent(), [])

    def test_finished_staff_director_run_is_not_eligible(self) -> None:
        _ = self.moved_director_run(finished=True)
        self.assertEqual(self.tick(START).returncode, 0)
        result = self.tick(START + 600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("inspected showrunner/unit-one:", result.stdout)
        self.assertEqual(self.sent(), [])
        self.assertFalse(self.watches["unit-one"].stretch_path.exists())

    def test_replacement_director_uses_the_recorded_director_of_the_held_run(self) -> None:
        _ = self.moved_director_run()
        old_session = unit_session("unit-old")
        self.run_records["active-run"][0]["main_agent"] = {"session_id": old_session}
        self.director_overrides["active-run"] = unit_session("unit-one")
        _ = self.unit("unit-old")
        self.states["unit-old"] = "standing-by"
        self.configure({"showrunner": ["unit-one", "unit-old"]})
        self.assertEqual(self.tick(START).returncode, 0)
        result = self.tick(START + 600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("inspected showrunner/unit-one: idle bump requested", result.stdout)
        self.assertNotIn("inspected showrunner/unit-old:", result.stdout)
        self.assertEqual(len(self.sent()), 2)

    def test_staff_director_without_a_held_run_is_not_eligible(self) -> None:
        self.unheld_runs.add("unit-one")
        self.assertEqual(self.tick(START).returncode, 0)
        result = self.tick(START + 600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("inspected showrunner/unit-one:", result.stdout)
        self.assertEqual(self.sent(), [])

    def test_staff_run_selection_uses_history_filenames(self) -> None:
        director = unit_session("unit-one")
        for alternate, selected in (("active-run", "unit-one"), ("unit-one-active", "unit-one")):
            with self.subTest(alternate=alternate):
                self.run_records = {alternate: [{
                    "event_type": "run_started", "run_started_at": 2.0, "working_dir": str(self.root),
                    "main_agent": {"session_id": director},
                }]}
                self.write_run_records()
                owner = staff.local_snapshot().by_current_session(director)
                assert owner is not None
                self.assertEqual(owner.run, staff.OpenRun(self.root / "held" / selected))

    def test_damaged_held_history_preserves_only_its_units_state(self) -> None:
        _ = self.unit("unit-two")
        self.configure({"showrunner": ["unit-one", "unit-two"]})
        self.assertEqual(self.tick(START).returncode, 0)
        path = self.watches["unit-one"].stretch_path
        saved = path.read_bytes()
        lookup = unit_lookup.HeldRunLookup.unfinished_held_run
        damaged = self.root / "history/runs/unit-one.jsonl"

        def damage(runs: unit_lookup.HeldRunLookup, session: str) -> unit_lookup.HeldRun | unit_lookup.HeldRunUnknown | unit_lookup.NoUnfinishedRun:
            if session == unit_session("unit-one"):
                _ = damaged.write_bytes(b"\xff\n")
            return lookup(runs, session)

        with mock.patch.object(unit_lookup.HeldRunLookup, "unfinished_held_run", damage):
            result = self.tick(START + 600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(path.read_bytes(), saved)
        lines = [line for line in result.stdout.splitlines() if "unit-one" in line]
        self.assertEqual(len(lines), 1)
        self.assertIn(str(damaged), lines[0])
        self.assertIn("run unknown", lines[0])
        self.assertIn("inspected showrunner/unit-two: idle bump requested", result.stdout)
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual({item["key"] for item in self.sent()},
                         {f"stall-watch:{unit_session('unit-two')}:{START}:bump",
                          f"stall-watch:{unit_session('unit-two')}:{START}:tell"})

    def test_inspection_deadline_prevents_later_history_reads_and_state_changes(self) -> None:
        _ = self.unit("unit-two")
        self.configure({"showrunner": ["unit-one", "unit-two"]})
        self.assertEqual(self.tick(START).returncode, 0)
        saved = {path: path.read_bytes() for path in self.state.glob("*.json")}
        (self.state / "inspection.cursor").unlink(missing_ok=True)
        clock = [0.0]
        original = unit_lookup.HeldRunLookup.unfinished_held_run
        sessions: list[str] = []

        def lookup(runs: unit_lookup.HeldRunLookup, session: str) -> unit_lookup.HeldRun | unit_lookup.HeldRunUnknown | unit_lookup.NoUnfinishedRun:
            sessions.append(session)
            found = original(runs, session)
            clock[0] = 100.0
            return found

        with (mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
              mock.patch.object(showrunners, "monotonic", side_effect=lambda: clock[0]),
              mock.patch.object(unit_lookup.HeldRunLookup, "unfinished_held_run", lookup),
              mock.patch.object(unit_runs, "held_by_session", wraps=unit_runs.held_by_session) as scan,
              mock.patch.object(stall_watch, "read_place") as panes):
            result = self.tick(START + 600)
        self.assertEqual(result.returncode, 0, result.stderr)
        scan.assert_not_called()
        self.assertEqual(sessions, [unit_session("unit-one")])
        panes.assert_not_called()
        self.assertEqual({path: path.read_bytes() for path in saved}, saved)
        self.assertEqual(self.sent(), [])

    def test_staff_unit_without_a_document_row_is_still_inspected(self) -> None:
        doc = self.root / "showrunner-production.md"
        _ = doc.write_text("\n".join(line for line in doc.read_text().splitlines() if "| unit-one |" not in line))
        self.assertEqual(self.tick(START).returncode, 0)
        result = self.tick(START + 600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("inspected showrunner/unit-one: idle bump requested", result.stdout)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})

    def test_a_stalled_discovery_keeps_prompt_work_and_returns_by_the_pass_deadline(self) -> None:
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        saved = self.prompt_state().read_text()
        reader = stalled_session_reader(self.root)
        errors = io.StringIO()
        began = time.monotonic()
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(stall_watch, "STATE_DIR", self.state),
              mock.patch.object(stall_watch, "processes", return_value=[]),
              mock.patch.multiple(showrunners, SESSIONS=reader, NOTIFIER_STATE_DIR=self.notifier),
              mock.patch.object(unit_lookup, "read_run_states", return_value=unit_lookup.RunStates({})),
              redirect_stderr(errors)):
            _ = stall_watch.tick(START + 60, deadline=began + 0.15)
        self.assertLess(time.monotonic() - began, 1.5)
        self.assertEqual(errors.getvalue().count("showrunners: skipping showrunner-showrunner:"), 1)
        self.assertEqual(self.prompt_state().read_text(), saved)
        self.assertEqual(self.sent(), [])

    def test_failed_production_discovery_still_alerts_the_healthy_production(self) -> None:
        self.assertEqual(self.tick(START).returncode, 0)
        self.configure({"aaa-stalled": [], "showrunner": ["unit-one"]})
        stalled = showrunner_relationship("aaa-stalled")
        original = showrunners.socket_for

        def lookup(target: str, *, deadline: float) -> str | None:
            if target == f"session:{stalled.current_session}":
                raise TimeoutError("fixture lookup timed out; retained")
            return original(target, deadline=deadline)

        with mock.patch.object(showrunners, "socket_for", side_effect=lookup):
            result = self.tick(START + 300)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr.count("fixture lookup timed out; retained"), 1)
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual({item["to"] for item in self.sent()},
                         {f"uds:{self.root / '204f532d-a97a-59e7-a6a7-caf86af3f5ee.sock'}", f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}"})

    def test_slow_discovery_and_inspection_keep_skipped_state_for_the_next_pass(self) -> None:
        _ = self.unit("unit-two")
        self.configure({"showrunner": ["unit-one", "unit-two"]})
        for pane in self.panes.values():
            pane.update(pane=EDIT_PROMPT, agent_status="blocked")
        self.assertEqual(self.tick(START).returncode, 0)
        saved = {path: path.read_bytes() for path in self.state.glob("*.json")}
        original = showrunners.registered_showrunners
        for stage in ("text", "status"):
            (self.state / "inspection.cursor").unlink(missing_ok=True)
            clock = [0.0]

            def discover(*, deadline: float, membership: staff.StaffSnapshot) -> showrunners.ShowrunnerDiscovery:
                found = original(deadline=deadline, membership=membership)
                clock[0] = 98.0
                return found

            def inspect(place: unit_lookup.Place, *arguments: object, **keywords: object) -> str:
                self.assertEqual(place.pane, "w1:p1")
                self.assertTrue(arguments)
                self.assertEqual(keywords["deadline"], 100.0)
                if stage == "text":
                    clock[0] = 100.0
                    raise HerdrFailure("fixture pane deadline exhausted")
                return EDIT_PROMPT

            def status(place: unit_lookup.Place, *, deadline: float) -> str:
                self.assertEqual(place.pane, "w1:p1")
                self.assertEqual(deadline - clock[0], 2.0)
                clock[0] = deadline
                raise HerdrFailure("fixture status deadline exhausted")

            with (self.subTest(stage=stage),
                  mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
                  mock.patch.object(showrunners, "monotonic", side_effect=lambda: clock[0]),
                  mock.patch.object(showrunners, "registered_showrunners", side_effect=discover),
                  mock.patch.object(stall_watch, "read_place", side_effect=inspect) as reads,
                  mock.patch.object(stall_watch, "agent_status", side_effect=status) as statuses):
                result = self.tick(START + 60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertLessEqual(clock[0], 110.0)
                self.assertEqual(reads.call_count, 1)
                self.assertEqual(statuses.call_count, int(stage == "status"))
                self.assertEqual(result.stderr.count("stall-watch: unit-one:"), 1)
                self.assertEqual(result.stderr.count("stall-watch: unit-two:"), 1)
                self.assertEqual({path: path.read_bytes() for path in self.state.glob("*.json")}, saved)
                self.assertEqual(self.sent(), [])
        with (mock.patch.object(stall_watch, "read_place", wraps=read_place) as reads,
              mock.patch.object(stall_watch, "agent_status", wraps=agent_status) as statuses):
            result = self.tick(START + 61)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(reads.call_count, 2)
        self.assertEqual(statuses.call_count, 2)
        self.assertEqual(len(self.prompt_notices()), 2)
        self.assertEqual(len(self.prompt_followups()), 2)

    def test_exhausted_first_attempt_rotates_without_changing_alert_state(self) -> None:
        _ = self.unit("unit-two")
        self.configure({"showrunner": ["unit-one", "unit-two"]})
        self.assertEqual(self.tick(START).returncode, 0)
        saved = {path: path.read_bytes() for path in self.state.glob("*.json")}
        original = showrunners.registered_showrunners
        for stage in ("text", "status", "text-failure", "status-failure"):
            with self.subTest(stage=stage):
                for path, content in saved.items():
                    _ = path.write_bytes(content)
                _ = self.send_log.write_text("")
                (self.state / "inspection.cursor").unlink(missing_ok=True)
                clock = [0.0]
                reads: list[str] = []

                def discover(*, deadline: float, membership: staff.StaffSnapshot) -> showrunners.ShowrunnerDiscovery:
                    found = original(deadline=deadline, membership=membership)
                    clock[0] = 98.0
                    return found

                def inspect(place: unit_lookup.Place, *arguments: object, **keywords: object) -> str:
                    del arguments
                    reads.append(place.pane)
                    if place.pane == "w1:p1" and stage.startswith("text"):
                        clock[0] = cast(float, keywords["deadline"])
                        if stage.endswith("failure"):
                            raise HerdrFailure("fixture text deadline exhausted")
                    return PANE

                def status(place: unit_lookup.Place, *, deadline: float) -> str:
                    if place.pane == "w1:p1" and stage.startswith("status"):
                        clock[0] = deadline
                        if stage.endswith("failure"):
                            raise HerdrFailure("fixture status deadline exhausted")
                    return "idle"

                for pass_number in range(2):
                    clock[0] = 0.0
                    reads.clear()
                    with (mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
                          mock.patch.object(showrunners, "monotonic", side_effect=lambda: clock[0]),
                          mock.patch.object(showrunners, "registered_showrunners", side_effect=discover),
                          mock.patch.object(stall_watch, "read_place", side_effect=inspect),
                          mock.patch.object(stall_watch, "agent_status", side_effect=status)):
                        result = self.tick(START + 300 + pass_number)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertLessEqual(clock[0], 100.0)
                    slow = self.state / (unit_session("unit-one") + ".json")
                    self.assertEqual(slow.read_bytes(), saved[slow])
                    if pass_number == 0:
                        self.assertEqual(reads, ["w1:p1"])
                        self.assertEqual({path: path.read_bytes() for path in saved}, saved)
                        self.assertEqual(self.sent(), [])
                    else:
                        self.assertEqual(reads[0], "w2:p1")
                        self.assertEqual(len(self.sent()), 2, "a found alert must use this pass's reserve")
                        self.assertIn(f"uds:{self.root / '3764fee6-1374-598d-bb7d-1511c0d8b8e9.sock'}", {item["to"] for item in self.sent()})

    def test_persistently_slow_leading_panes_cannot_starve_later_alerts(self) -> None:
        names = ["unit-one", *(f"unit-{number}" for number in range(2, 14))]
        for name in names[1:]:
            _ = self.unit(name)
        self.configure({"showrunner": names})
        self.assertEqual(self.tick(START).returncode, 0)
        clock = [0.0]
        inspected: list[str] = []
        ordered_panes = [f"w{names.index(name) + 1}:p1" for name in sorted(names)]
        previous_first = ordered_panes[0]

        def slow(place: unit_lookup.Place, *arguments: object, **keywords: object) -> str:
            del arguments, keywords
            inspected.append(place.pane)
            clock[0] += 10.0
            return PANE

        for pass_number in range(len(names)):
            clock[0] = 0.0
            inspected.clear()
            with (mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
                  mock.patch.object(showrunners, "monotonic", side_effect=lambda: clock[0]),
                  mock.patch.object(stall_watch, "read_place", side_effect=slow),
                  mock.patch.object(stall_watch, "agent_status", return_value="idle")):
                result = self.tick(START + 300 + pass_number)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertLessEqual(clock[0], 100.0)
            if pass_number == 0:
                self.assertEqual(len(self.sent()), 18, "alerts found in this pass must use its reserve")
            expected = ordered_panes[(ordered_panes.index(previous_first) + 1) % len(names)]
            self.assertEqual(inspected[0], expected, "the last pass's first attempt yields to its successor")
            previous_first = inspected[0]
        self.assertEqual(len(self.sent()), len(names) * 2)
        self.assertEqual({item["to"] for item in self.sent() if item["to"] != f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}"},
                         {f"uds:{self.root / (unit_session(name) + '.sock')}" for name in names})

    def test_failed_leading_reads_do_not_starve_a_healthy_pane(self) -> None:
        names = ["unit-one", *(f"unit-{number}" for number in range(2, 14))]
        for name in names[1:]:
            _ = self.unit(name)
        self.configure({"showrunner": names})
        self.assertEqual(self.tick(START).returncode, 0)
        clock = [0.0]

        def inspect(place: unit_lookup.Place, *arguments: object, **keywords: object) -> str:
            del arguments, keywords
            clock[0] += 10.0
            if place.pane != "w13:p1":
                raise HerdrFailure("fixture reader unavailable")
            return PANE

        for pass_number in range(len(names)):
            clock[0] = 0.0
            with (mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
                  mock.patch.object(showrunners, "monotonic", side_effect=lambda: clock[0]),
                  mock.patch.object(stall_watch, "read_place", side_effect=inspect),
                  mock.patch.object(stall_watch, "agent_status", return_value="idle")):
                self.assertEqual(self.tick(START + 300 + pass_number).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        self.assertIn(f"uds:{self.root / 'fdf3198c-88d1-5942-8de0-ccb90fa5c7b6.sock'}", {item["to"] for item in self.sent()})

    def test_a_herdr_unit_is_watched_through_a_joined_400_line_read(self) -> None:
        self.panes["unit-one"].update(session="native", label="native")
        first = self.tick(START, subprocess_cli=True)
        second = self.tick(START + 300, subprocess_cli=True)
        self.assertEqual((first.returncode, second.returncode), (0, 0), first.stderr + second.stderr)
        self.assertEqual(len(self.sent()), 2)
        calls = (self.root / "herdr.log").read_text().splitlines()
        self.assertIn(json.dumps(["--session", "native", "pane", "read", "w1:p1", "--source",
                                  "recent-unwrapped", "--lines", "400"]), calls)

    def test_reported_unit_is_not_bumped_again_after_its_session_is_renamed(self) -> None:
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 300).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        # A rename changes the herdr label and the Claude name. The mark, and so the unit, stays.
        self.panes["unit-one"].update(session="renamed-by-the-user", label="renamed-by-the-user")
        record_path = self.sessions / f"{self.unit_one_pid}.json"
        record = cast(dict[str, object], json.loads(record_path.read_text()))
        _ = record_path.write_text(json.dumps({**record, "name": "renamed-by-the-user"}))
        self.assertEqual(self.tick(START + 301).returncode, 0)
        self.assertEqual(len(self.sent()), 2)

    def test_stalled_unit_waits_at_gate_then_bumps_after_own_holding_returns(self) -> None:
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.tick(START + 300).returncode, 0)
        first = self.sent()
        self.assertEqual(len(first), 2)
        self.assertEqual({item["from"] for item in first}, {"stall-watch"})
        bump = next(item for item in first if item["key"].endswith(":bump"))
        tell = next(item for item in first if item["key"].endswith(":tell"))
        self.assertEqual(bump["to"], f"uds:{self.root / '204f532d-a97a-59e7-a6a7-caf86af3f5ee.sock'}")
        self.assertEqual(tell["to"], f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}")
        self.assertIn("idle since 12:00 PDT", bump["text"])
        self.assertIn("Continue your run", bump["text"])
        self.assertIn("Last status: none on screen", tell["text"])
        self.assertEqual(self.tick(START + 360).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        self.panes["unit-one"]["pane"] = "reply text\n" + PANE
        self.assertEqual(self.tick(START + 361).returncode, 0)
        self.assertEqual(self.tick(START + 661).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        self.panes["unit-one"]["pane"] = "— gate: ready for next step\n"
        self.assertEqual(self.tick(START + 662).returncode, 0)
        self.assertEqual(self.tick(START + 962).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        self.panes["unit-one"]["pane"] += "— holding: ready for next task\n"
        self.assertEqual(self.tick(START + 963).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual(self.tick(START + 1263).returncode, 0)
        second = self.sent()[2:]
        self.assertEqual(len(second), 2)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in second}, {"bump", "tell"})
        self.assertIn("nothing running; bumped", next(item["text"] for item in second if item["key"].endswith(":tell")))
        self.assertNotEqual({item["key"] for item in first}, {item["key"] for item in second})

    def test_stalled_unit_bumps_again_when_its_status_names_only_own_work(self) -> None:
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.tick(START + 300).returncode, 0)
        first = self.sent()
        self.assertEqual(len(first), 2)
        self.assertEqual(self.tick(START + 360).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        self.panes["unit-one"]["pane"] = "reply text\n" + PANE
        self.assertEqual(self.tick(START + 361).returncode, 0)
        self.assertEqual(self.tick(START + 661).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        self.panes["unit-one"]["pane"] = "— holding: ready for next step\n"
        self.assertEqual(self.tick(START + 662).returncode, 0)
        self.assertEqual(self.tick(START + 962).returncode, 0)
        second = self.sent()[2:]
        self.assertEqual(len(second), 2)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in second}, {"bump", "tell"})
        self.assertIn("nothing running; bumped", next(item["text"] for item in second if item["key"].endswith(":tell")))
        self.assertNotEqual({item["key"] for item in first}, {item["key"] for item in second})

    def test_a_unit_at_a_permission_prompt_alerts_the_user_once_and_is_not_bumped(self) -> None:
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.sent(), [])
        # A failed alert is sent again on the next tick.
        _ = self.fail_file.write_text('["user"]')
        failed = self.tick(START + 60)
        self.assertIn("alert", failed.stderr)
        _ = self.fail_file.write_text("[]")
        self.assertEqual(self.tick(START + 120).returncode, 0)
        self.assertEqual(self.tick(START + 900).returncode, 0)
        alerts = self.prompt_followups()
        self.assertEqual(len(alerts), 2, alerts)
        self.assertEqual(alerts[-1]["to"], "user")
        self.assertEqual(alerts[-1]["text-id"], "stall_watch.permission_prompt")
        self.assertEqual(alerts[-1]["need"], "blocked")
        values = self.last_alert_values()
        self.assertEqual((values["unit"], values["request"], values["since"]), ("unit-one", "edit panes.py", "12:00 PDT"))
        # The alert has the unit's key, which a retire cancels it by.
        self.assertEqual(alerts[-1]["key"], PROMPT_KEY)
        # No bump while it waits; its owner has received exactly one notice.
        self.assertEqual(len(self.prompt_notices()), 1)
        self.assertNotIn("uds:", " ".join(item["to"] for item in alerts))
        # The prompt is answered: the alert is retired, the idle clock starts again, and a new prompt alerts again.
        self.panes["unit-one"]["agent_status"] = "idle"
        self.panes["unit-one"]["pane"] = "— holding: ready for next step\n"
        self.assertEqual(self.tick(START + 960).returncode, 0)
        self.assertEqual(self.prompt_followups()[2:], [RETIRE])
        self.assertFalse(self.prompt_state().exists())
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.assertEqual(self.tick(START + 1000).returncode, 0)
        self.tell_prompt_owner(START + 1060)
        self.assertEqual(self.tick(START + 1060).returncode, 0)
        self.assertEqual([(item["to"], item["key"], item.get("command")) for item in self.prompt_followups()[3:]],
                         [("user", PROMPT_KEY, None)])
        self.assertEqual(len(self.prompt_notices()), 2)

    def test_a_prompt_tells_its_owner_once_then_alerts_only_after_the_configured_grace(self) -> None:
        _ = self.watch_settings(prompt_grace_seconds="120")
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 59).returncode, 0)
        self.assertEqual(self.sent(), [])
        self.tell_prompt_owner(START + 60)
        self.assertIn("edit panes.py", self.prompt_notices()[0]["text"])
        prompt = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
        told = prompt.get("told", 0)
        self.assertEqual(told, START + 60)
        self.assertFalse(prompt["alerted"])
        self.assertEqual(self.tick(told + 119).returncode, 0)
        self.assertEqual(self.prompt_followups(), [])
        self.assertEqual(self.tick(told + 120).returncode, 0)
        self.assertEqual([item["to"] for item in self.prompt_followups()], ["user"])
        self.assertEqual(self.tick(START + 900).returncode, 0)
        self.assertEqual(len(self.prompt_notices()), 1)
        self.assertEqual(len(self.prompt_followups()), 1)

    def test_unknown_agent_state_does_not_retire_a_pending_permission_prompt(self) -> None:
        self.panes["unit-one"].update(agent_status="blocked", pane=EDIT_PROMPT)
        self.assertEqual(self.tick(START).returncode, 0)
        saved = self.prompt_state().read_bytes()
        self.panes["unit-one"]["agent_status"] = "future-state"
        with mock.patch.object(stall_watch, "end_prompt", side_effect=AssertionError("unknown is not settled")):
            self.assertEqual(self.tick(START + 10).returncode, 0)
        self.assertEqual(self.prompt_state().read_bytes(), saved)
        self.assertEqual(self.prompt_followups(), [])

    def test_a_stale_launch_in_an_empty_pane_preserves_another_units_prompt(self) -> None:
        self.panes["unit-one"].update(agent_status="blocked", pane=EDIT_PROMPT)
        self.assertEqual(self.tick(START).returncode, 0)
        saved = self.prompt_state().read_bytes()
        other = unit_membership("showrunner", "unit-two")
        place = herdr.HerdrPlace("agents", "w1:p1")
        launch = pane_record.launch(place.pane, unit_session("unit-one"), str(self.root), {}, ["claude"])
        shell = herdr.HerdrProcess(991001, place, {"CLAUDE_CODE_SESSION_ID": other.current_session},
                                   "zsh", str(self.root))
        with (mock.patch.object(herdr, "live_sessions", return_value=[{"name": place.session}]),
              mock.patch.object(pane_reader.HerdrReader, "listed", return_value=[{"pane_id": place.pane}]),
              mock.patch.object(pane_reader.HerdrReader, "result", return_value={"process_info": {
                  "shell_pid": shell.pid, "foreground_process_group_id": shell.pid,
                  "foreground_processes": [{"pid": shell.pid, "argv": ["zsh"]}],
              }})):
            observed = tuple(item for item in unit_lookup._herdr_labeled(  # pyright: ignore[reportPrivateUsage]
                {}, unit_lookup.ClaudeRegistryEvidence({}, unit_lookup.RecordsRead()), [shell])
                             if isinstance(item, unit_lookup.LabeledSession))
        with (mock.patch.object(herdr, "shared_session", return_value=place.session),
              mock.patch.object(unit_lookup, "observed_session_labels",
                                return_value=session_staff.SessionLabelObservations(observed)),
              mock.patch.object(session_staff, "member_sources",
                                return_value=session_staff.MemberSources((launch,))),
              mock.patch.object(stall_watch, "end_prompt", wraps=stall_watch.end_prompt) as retire,
              mock.patch.object(stall_watch, "read_place") as read_pane):
            self.assertEqual(unit_lookup.checked_unit("showrunner", "unit-one"),
                             unit_lookup.ProvedAbsentUnit(session_staff.NoUnitPane()))
            result = self.tick(START + 10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(cast(stall_watch.WatchedUnit, call.args[0]).name != "unit-one"
                            for call in retire.call_args_list))
        read_pane.assert_not_called()
        self.assertEqual(self.prompt_state().read_bytes(), saved)
        self.assertEqual(self.prompt_followups(), [])

    def test_a_missing_process_start_reports_an_unknown_owner_and_preserves_the_prompt(self) -> None:
        self.panes["unit-one"].update(agent_status="blocked", pane=EDIT_PROMPT)
        self.assertEqual(self.tick(START).returncode, 0)
        saved = self.prompt_state().read_bytes()
        pid = int(self.panes["unit-one"]["pid"])
        path = self.sessions / f"{pid}.json"
        fields = cast(dict[str, object], json.loads(path.read_text()))
        del fields["procStart"]
        _ = path.write_text(json.dumps(fields))
        result = self.tick(START + 10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"stall-watch: unit-one: the session record of pid {pid} has no recorded process start",
                      result.stderr)
        self.assertEqual(self.prompt_state().read_bytes(), saved)
        self.assertEqual(self.prompt_followups(), [])

    def test_a_prompt_answered_during_the_owner_grace_never_pushes(self) -> None:
        _ = self.watch_settings(prompt_grace_seconds="120")
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        self.tell_prompt_owner(START + 60)
        self.panes["unit-one"]["agent_status"] = "idle"
        self.panes["unit-one"]["pane"] = "— done: permission answered\n"
        self.assertEqual(self.tick(START + 90).returncode, 0)
        self.assertEqual(self.tick(START + 900).returncode, 0)
        self.assertEqual(len(self.prompt_notices()), 1)
        self.assertEqual(self.prompt_followups(), [])
        self.assertFalse(self.prompt_state().exists())

    def test_the_grace_is_reread_from_the_person_edited_file(self) -> None:
        _ = self.watch_settings(prompt_grace_seconds="600")
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        self.tell_prompt_owner(START + 60)
        told = START + 60
        self.assertEqual(self.tick(told + 120).returncode, 0)
        self.assertEqual(self.prompt_followups(), [])
        _ = self.watch_settings(prompt_grace_seconds="120")
        self.assertEqual(self.tick(told + 120).returncode, 0)
        self.assertEqual([item["to"] for item in self.prompt_followups()], ["user"])
        self.assertEqual(len(self.prompt_notices()), 1)

    def test_a_permanently_failed_owner_notice_cannot_delay_the_user_alert(self) -> None:
        _ = self.watch_settings(prompt_grace_seconds="120")
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        _ = self.fail_file.write_text(json.dumps([f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}"]))
        for offset in (60, 179):
            failed = self.tick(START + offset)
            self.assertIn("prompt-owner", failed.stderr)
            self.assertEqual(self.prompt_followups(), [])
        self.assertEqual(self.tick(START + 180).returncode, 0)
        self.assertEqual([item["to"] for item in self.prompt_followups()], ["user"])
        prompt = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
        self.assertNotIn("told", prompt)
        _ = self.tick(START + 240)
        self.assertEqual(len(self.prompt_notices()), 4)
        self.assertEqual(len(self.prompt_followups()), 1)

    def test_invalid_or_missing_grace_alerts_a_still_blocked_prompt(self) -> None:
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        for setting in ("invalid", "missing"):
            with self.subTest(setting=setting):
                self.prompt_state().unlink(missing_ok=True)
                _ = self.tick(START)
                self.write_grace_fault(setting)
                before = len(self.prompt_followups())
                result = self.tick(START + 60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("using zero prompt grace", result.stderr)
                self.assertEqual(len(self.prompt_followups()), before + 1)
                self.assertEqual(self.prompt_followups()[-1]["to"], "user")
        self.assertEqual(len(self.prompt_notices()), 2)

    def test_stop_retires_a_transferred_units_current_production_key(self) -> None:
        from scripts.agents import pane_record
        from scripts.agents import pane_record as staff_launches

        self.configure({"showrunner": ["unit-one"], "receiver": []})
        row = unit_membership("showrunner", "unit-one")
        receiver = showrunner_relationship("receiver")
        _ = staff.move(row.id, staff.ReportsTo(receiver.id))
        launches = self.root / "launches"
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(pane_record, "RECORD_DIR", launches),
              mock.patch.object(staff_launches, "RECORD_DIR", launches),
              mock.patch.object(showrunners, "NOTIFIER_STATE_DIR", self.notifier),
              mock.patch.object(herdr, "shared_session", return_value="agents"),
              mock.patch.multiple(stall_watch, STATE_DIR=self.state, SEND=self.bin / "send.py")):
            launch = pane_record.launch("w1:p1", "204f532d-a97a-59e7-a6a7-caf86af3f5ee", str(self.root),
                {('' + 'SHOWRUNNER_' + 'UNIT'): "showrunner", ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "unit-one", "STAFF_ID": row.id},
                ["claude", "-n", "unit-one"])
            pane_record.write("agents", launch)
            self.state.mkdir()
            path = stall_watch.watched_staff_unit("receiver", "unit-one", row).prompt_path
            stall_watch.save_prompt(path, stall_watch.PromptWait(
                session_id="204f532d-a97a-59e7-a6a7-caf86af3f5ee", created=START, key=PROMPT_KEY,
                since=START, alerted=True, tool="tool", retiring=False))
            stall_watch.retire_session_prompt("204f532d-a97a-59e7-a6a7-caf86af3f5ee")
            self.assertTrue(path.exists())
            self.assertEqual(self.sent(), [])
            pending = stall_watch.cancellation_requests()
            self.assertEqual(len(pending.deliveries), 1)
            stall_watch.send_all(pending.deliveries, START)
            stall_watch.finish_cancellations(pending.requests)
            self.assertFalse(path.exists())
        self.assertEqual(self.sent(), [{**RETIRE, "key": PROMPT_KEY}])

    def test_a_resume_during_a_running_tick_retires_the_observation_then_observes_the_new_prompt(self) -> None:
        self.environment["CLAUDE_CODE_SESSION_ID"] = ""
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        transcript = self.projects / "project/204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        _ = transcript.write_text(tool_call("Edit", {"file_path": "note.txt"}, START - 30))
        from scripts.accounts import accounts
        from scripts.agents import stop_resume
        destination = accounts.MoveTargetReady(accounts.NamedAccount("claude2", self.root / ".claude2"))
        wall = [float(START)]
        # Observation starts before stop/resume, even when pane reading finishes afterwards.
        def resumed(session: str, **options: object) -> stop_resume.ClaudeUp:
            self.assertEqual(session, "204f532d-a97a-59e7-a6a7-caf86af3f5ee")
            self.assertEqual(options["why"], "account move")
            wall[0] = START + 2
            return stop_resume.ClaudeUp(session, "w1:p1", "claude2")
        def resume_during_inspection(*arguments: object, **keywords: object) -> str:
            self.assertTrue(arguments)
            self.assertTrue(keywords)
            wall[0] = START + 1
            self.assertIsInstance(stop_resume.move("204f532d-a97a-59e7-a6a7-caf86af3f5ee", "claude2", why="account move"),
                                  stop_resume.ClaudeUp)
            return EDIT_PROMPT
        with (mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": ""}),
              mock.patch.object(time, "time", side_effect=lambda: wall[0]),
              mock.patch("scripts.production.stall_watch.STATE_DIR", self.state),
              mock.patch.object(accounts, "check_move_target", return_value=destination),
              mock.patch.object(stop_resume, "_record_launches"),
              mock.patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              mock.patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning("204f532d-a97a-59e7-a6a7-caf86af3f5ee")),
              mock.patch.object(stop_resume, "resume", side_effect=resumed),
              mock.patch.object(stall_watch, "read_place", side_effect=resume_during_inspection)):
            self.assertEqual(self.tick(START).returncode, 0)
        prompt = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
        self.assertEqual((prompt["session_id"], prompt["created"], prompt["since"], prompt["key"]),
                         ("204f532d-a97a-59e7-a6a7-caf86af3f5ee", START, START - 30, PROMPT_KEY))
        self.assertEqual(self.tick(START + 60).returncode, 0)
        self.assertFalse(self.prompt_state().exists(), "the observation that straddled stop is retired")
        with mock.patch.object(time, "time", return_value=START + 61):
            self.assertEqual(self.tick(START + 61).returncode, 0)
        prompt = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
        self.assertFalse(prompt["retiring"])
        self.assertEqual(prompt["created"], START + 61, "the next pass observes the resumed prompt afresh")
        self.assertEqual(list(self.state.glob("*.prompt.cancel.json")), [])
        self.assertEqual([item for item in self.sent() if item.get("command") == "retire"], [RETIRE])
        self.assertEqual(len(self.prompt_notices()), 1)
        self.assertEqual(len(self.prompt_followups()), 2)

    def test_a_stop_after_status_read_retires_the_observation_even_after_labels_and_launch_disappear(self) -> None:
        self.environment["CLAUDE_CODE_SESSION_ID"] = ""
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        transcript = self.projects / "project/204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        _ = transcript.write_text(tool_call("Edit", {"file_path": "note.txt"}, START - 300))
        wall = [float(START)]

        def stop_after_status(*arguments: object, **keywords: object) -> str:
            self.assertTrue(arguments)
            self.assertTrue(keywords)
            wall[0] = START + 1
            self.stop_unit().unlink()
            self.panes.clear()
            return "blocked"

        with (mock.patch.object(time, "time", side_effect=lambda: wall[0]),
              mock.patch.object(stall_watch, "agent_status", side_effect=stop_after_status)):
            self.assertEqual(self.tick(START + 200).returncode, 0)
        self.assertTrue(self.prompt_state().exists())
        self.assertEqual(self.tick(START + 201).returncode, 0)
        self.assertFalse(self.prompt_state().exists())
        self.assertEqual(list(self.state.glob("*.prompt.cancel.json")), [])
        self.assertEqual([item["key"] for item in self.prompt_followups()], [PROMPT_KEY, PROMPT_KEY])
        self.assertEqual(self.prompt_followups()[-1], RETIRE)
        self.assertEqual(len(self.prompt_notices()), 1)
        before = self.sent()
        self.assertEqual(self.tick(START + 202).returncode, 0)
        self.assertEqual(self.sent(), before)

    def test_a_legacy_orphan_cannot_block_a_stopped_units_retirement_after_launch_deletion(self) -> None:
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        self.assertEqual(self.tick(START).returncode, 0)
        orphan = self.state / "aaa-orphan.prompt.json"
        orphan_key = "stall-watch:prompt:retired:orphan"
        _ = orphan.write_text(json.dumps({"since": START, "alerted": True, "key": orphan_key}))
        launch = self.stop_unit()
        launch.unlink()
        self.panes.clear()
        result = self.tick(START + 1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.count(str(orphan)), 1)
        self.assertCountEqual(self.prompt_followups(), [RETIRE, {**RETIRE, "key": orphan_key}])
        self.assertFalse(orphan.exists(), "the orphan itself must be retired, not just skipped")
        self.assertFalse(self.prompt_state().exists())
        self.assertEqual(list(self.state.glob("*.prompt.cancel.json")), [])
        before = self.sent()
        self.assertEqual(self.tick(START + 2).returncode, 0)
        self.assertEqual(self.sent(), before)
        self.assertEqual(len(self.prompt_notices()), 0)

    def test_an_unreadable_matching_prompt_keeps_its_cancellation_until_the_next_readable_pass(self) -> None:
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        self.assertEqual(self.tick(START).returncode, 0)
        launch = self.stop_unit()
        path = self.prompt_state()
        read = Path.read_text

        def unreadable(saved: Path, *arguments: object, **options: object) -> str:
            if saved == path:
                raise PermissionError("fixture prompt temporarily unreadable")
            self.assertFalse(arguments)
            encoding = options.get("encoding")
            return read(saved, encoding=encoding if isinstance(encoding, str) else None)

        with mock.patch.object(Path, "read_text", unreadable):
            result = self.tick(START + 1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.count(str(path)), 1, "one warning despite repeated cancellation scans")
        self.assertTrue(list(self.state.glob("*.prompt.cancel.json")))
        self.assertEqual(self.sent(), [])
        launch.unlink()
        self.panes.clear()
        self.assertEqual(self.tick(START + 2).returncode, 0)
        self.assertFalse(path.exists())
        self.assertEqual(self.prompt_followups(), [RETIRE])
        self.assertEqual(list(self.state.glob("*.prompt.cancel.json")), [])
        self.assertEqual(len(self.prompt_notices()), 0)

    def test_malformed_prompt_shapes_and_nonfinite_clocks_cannot_stop_other_alerts(self) -> None:
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        self.state.mkdir(exist_ok=True)
        bad = [self.state / f"bad-{number}.prompt.json" for number in range(7)]
        records: list[object] = [[], None,
            {"since": float("nan"), "alerted": True, "key": "bad-nan"},
            {"since": START, "created": float("inf"), "alerted": True, "key": "bad-inf", "session_id": "old"},
            {"since": START, "created": START, "alerted": True, "key": "bad-told", "session_id": "old", "told": float("nan")},
            {"since": START, "alerted": True}]
        for path, record in zip(bad, records):
            _ = path.write_text(json.dumps(record))
        _ = bad[-1].write_text("{")
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in bad:
            self.assertEqual(result.stderr.count(str(path)), 1)
            self.assertFalse(path.exists())
        self.assertCountEqual([item["key"] for item in self.prompt_followups()], ["bad-nan", "bad-inf", "bad-told"])
        self.assertEqual(self.tick(START + 60).returncode, 0)
        self.assertEqual(len(self.prompt_notices()), 1)
        self.assertEqual([item["key"] for item in self.prompt_followups() if item.get("command") != "retire"], [PROMPT_KEY])

    def test_legacy_identified_state_is_migrated_before_cancellation_matching(self) -> None:
        self.state.mkdir(exist_ok=True)
        path = self.state / "legacy.prompt.json"
        _ = path.write_text(json.dumps({"since": START, "session_id": "sid-old", "key": "legacy-key", "alerted": True}))
        os.utime(path, (START, START))
        with mock.patch.object(stall_watch, "STATE_DIR", self.state):
            stall_watch.retire_session_prompt("sid-old")
        result = self.tick(START + 1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.count(str(path)), 1)
        self.assertFalse(path.exists())
        self.assertEqual(self.prompt_followups(), [{**RETIRE, "key": "legacy-key"}])
        self.assertEqual(list(self.state.glob("*.prompt.cancel.json")), [])
        self.assertEqual(len(self.prompt_notices()), 0)

    def test_unconfirmed_unit_alert_keeps_its_old_key_until_retirement(self) -> None:
        self.state.mkdir()
        path = self.prompt_state()
        row = unit_membership("showrunner", "unit-one")
        old_key = f"stall-watch:prompt:{row.id}"
        stall_watch.save_prompt(path, stall_watch.PromptWait(
            session_id=row.current_session, created=START - 120, key=old_key, since=START - 120,
            alerted=False, tool="", retiring=False, told=START - 60))
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([item["key"] for item in self.prompt_followups()], [old_key])
        saved = stall_watch.saved_prompt(path)
        assert saved is not None
        self.assertEqual(saved["key"], old_key)
        self.assertTrue(saved["alerted"])
        self.panes["unit-one"].update(pane=PANE, agent_status="idle")
        result = self.tick(START + 60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.prompt_followups()[1:], [{**RETIRE, "key": old_key}])
        self.assertFalse(path.exists())
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        for offset in (120, 180):
            result = self.tick(START + offset)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([item["key"] for item in self.prompt_followups()], [old_key, old_key, PROMPT_KEY])

    def test_unit_wait_saved_before_grace_alerts_once_under_its_old_key(self) -> None:
        _ = self.watch_settings(prompt_grace_seconds="120")
        row = unit_membership("showrunner", "unit-one")
        old_key = f"stall-watch:prompt:{row.id}"
        since = START - 90
        self.state.mkdir()
        stall_watch.save_prompt(self.prompt_state(), stall_watch.PromptWait(
            session_id=row.current_session, created=since, key=old_key, since=since,
            alerted=False, tool="", retiring=False, told=since + 60))
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        result = self.tick(START + 89)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.prompt_followups(), [])
        for offset in (90, 150):
            result = self.tick(START + offset)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([item["key"] for item in self.prompt_followups()], [old_key])
        case_path = self.root / "state/message/rca/261006-1.json"
        case = cast(rca.Case, json.loads(case_path.read_text()))
        self.assertEqual(case["alert_key"], old_key)
        self.panes["unit-one"].update(pane=PANE, agent_status="idle")
        result = self.tick(START + 210)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.prompt_followups()[1:], [{**RETIRE, "key": old_key}])
        self.assertFalse(self.prompt_state().exists())

    def test_failed_atomic_prompt_or_cancel_replace_leaves_no_temporary_file(self) -> None:
        self.state.mkdir(exist_ok=True)
        path = self.prompt_state()
        prompt = stall_watch.PromptWait(session_id="unit", created=START, key=PROMPT_KEY,
            since=START, alerted=False, tool="", retiring=False)
        with mock.patch.object(stall_watch, "STATE_DIR", self.state):
            stall_watch.save_prompt(path, prompt)
            before = path.read_bytes()
            with mock.patch.object(os, "replace", side_effect=OSError("fixture failed replace")):
                with self.assertRaisesRegex(OSError, "fixture failed replace"):
                    stall_watch.retire_session_prompt("unit")
                with self.assertRaisesRegex(OSError, "fixture failed replace"):
                    stall_watch.save_prompt(path, {**prompt, "alerted": True})
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(self.state.iterdir()), [path])
            stall_watch.retire_session_prompt("unit")
            stall_watch.retire_session_prompt("unit")
            self.assertEqual(len(list(self.state.glob("*.prompt.cancel.json"))), 2)

    def test_slow_inspection_does_not_move_the_prompts_escalation_deadline(self) -> None:
        _ = self.watch_settings(prompt_grace_seconds="120")
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        elapsed = [0.0]
        original = stall_watch.processes

        def slow_scan(*, deadline: float, limits: stall_watch.SenderLimits | None = None
                      ) -> stall_watch.ProcessRows | stall_watch.ProcessSnapshotFailure:
            found = original(deadline=deadline, limits=limits)
            elapsed[0] = 90.0
            return found

        began = time.monotonic()
        with (mock.patch.object(time, "monotonic", side_effect=lambda: began + elapsed[0]),
              mock.patch.object(stall_watch, "processes", side_effect=slow_scan)):
            self.tell_prompt_owner(START + 60)
        prompt = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
        self.assertEqual(prompt.get("told", 0), START + 60)
        self.assertEqual(self.tick(START + 179).returncode, 0)
        self.assertEqual(self.prompt_followups(), [])
        self.panes["unit-one"]["agent_status"] = "idle"
        self.panes["unit-one"]["pane"] = "— done: answered\n"
        _ = self.tick(START + 200)
        self.assertEqual(self.prompt_followups(), [])
        self.assertEqual(len(self.prompt_notices()), 1)

    def test_invalid_grace_still_retires_cleared_alerts_and_recovers_pending_cases(self) -> None:
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        with mock.patch.object(rca, "save", side_effect=OSError("case disk unavailable")):
            _ = self.tick(START + 60)
        self.panes["unit-one"]["agent_status"] = "idle"
        self.panes["unit-one"]["pane"] = "— done: answered\n"
        for setting in ("invalid", "missing"):
            with self.subTest(setting=setting):
                self.write_grace_fault(setting)
                result = self.tick(START + 120)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("using zero prompt grace", result.stderr)
                self.assertFalse(self.prompt_state().exists())
                self.assertEqual(self.prompt_followups()[1:], [RETIRE])
                self.assertEqual([item["key"] for item in self.owner_messages()], ["rca-261006-1"])
        result = self.tick(START + 120 + 1800)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([item["key"] for item in self.owner_messages()], ["rca-261006-1", "rca-261006-1-remind"])
        self.assertEqual(len(self.prompt_notices()), 1)

    def test_a_unit_at_a_prompt_with_the_auto_deny_banner_gets_no_alert_and_no_bump(self) -> None:
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = AUTO_DENY_PROMPT
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 60).returncode, 0)
        self.assertEqual(self.tick(START + 900).returncode, 0)
        self.assertEqual(self.sent(), [])
        # The same unit at a prompt without the banner waits on the user, and its alert time starts then.
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        self.assertEqual(self.tick(START + 901).returncode, 0)
        self.assertEqual(self.sent(), [])
        self.tell_prompt_owner(START + 961)
        self.assertEqual(self.tick(START + 961).returncode, 0)
        self.assertEqual([item["to"] for item in self.prompt_followups()], ["user"])
        self.assertEqual(len(self.prompt_notices()), 1)

    def test_the_request_is_read_from_the_prompt_at_the_bottom_of_the_pane(self) -> None:
        from scripts.production import stall_watch
        self.assertEqual(stall_watch.prompt_request(EDIT_PROMPT), "edit panes.py")
        self.assertEqual(stall_watch.prompt_request(BASH_PROMPT),
                         "run a shell command to read lines 5 to the end of a saved output")
        self.assertEqual(stall_watch.prompt_request(" Do you want to create notes.md?\n ❯ 1. Yes\n"), "create notes.md")
        self.assertEqual(stall_watch.prompt_request("Bash command\n\n   ls\n\n Do you want to proceed?\n"),
                         "run a shell command")
        self.assertEqual(stall_watch.prompt_request("— holding: waiting\n"), "go on with its work")

    def test_the_request_skips_the_auto_deny_banner(self) -> None:
        from scripts.production import stall_watch
        self.assertEqual(stall_watch.prompt_request(AUTO_DENY_PROMPT),
                         "run a shell command to read lines 5 to the end of a saved output")
        self.assertTrue(stall_watch.auto_denied(AUTO_DENY_PROMPT))
        # The banner quoted in the transcript above a prompt is not the prompt's own banner.
        quoted = " The push said ⚠ Claude Code will automatically deny this request in 0:41.\n\n" + EDIT_PROMPT
        self.assertFalse(stall_watch.auto_denied(quoted))

    def test_the_request_comes_from_the_pending_tool_call_in_the_transcript(self) -> None:
        from scripts.production import stall_watch
        call = stall_watch.PendingTool("toolu_1", "Bash", dict(DELETE_CALL), START)
        # A Bash call reads as its command with each path shown by its file name, never as its description,
        # also when the screen shows a description or the outside warning.
        for pane in ("", BASH_PROMPT, OUTSIDE_PROMPT):
            self.assertEqual(stall_watch.prompt_request(pane, call), "run rm -f b1e4yc8b9.txt")
        for path, request in (("/home/natepiano/rust/x/src/panes.py", "edit panes.py"),
                              ("/home/natepiano/rust/x/src/line\nbreak.py", "edit line break.py")):
            with self.subTest(path=path):
                edit = stall_watch.PendingTool("toolu_1", "Edit", {"file_path": path}, START)
                self.assertEqual(stall_watch.prompt_request("", edit), request)
        # A tool the transcript cannot word falls back to the prompt on screen.
        other = stall_watch.PendingTool("toolu_1", "WebFetch", {"url": "https://example.com"}, START)
        self.assertEqual(stall_watch.prompt_request(EDIT_PROMPT, other), "edit panes.py")

    def test_a_wrapped_prompt_with_the_outside_warning_reads_as_a_whole_sentence(self) -> None:
        from scripts.production import stall_watch
        self.assertEqual(stall_watch.prompt_request(OUTSIDE_PROMPT),
                         DELETE_REQUEST)
        # Without the warning, the wrapped description is the request, joined into one sentence.
        unwarned = OUTSIDE_PROMPT[:OUTSIDE_PROMPT.index("\n\n   rm -f deletes")] + "\n\n Do you want to proceed?\n"
        self.assertEqual(stall_watch.prompt_request(unwarned),
                         "run a shell command to write the 212 enrolled state and confirm the prompt names the worktree")

    def test_the_wait_starts_at_the_pending_tool_call_before_herdr_reports_blocked(self) -> None:
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        made = START - 3 * 3600
        _ = transcript.write_text(tool_call("Bash", DELETE_CALL, made))
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = OUTSIDE_PROMPT
        # An old pending call tells the owner at once; a zero-grace fixture alerts next tick.
        self.tell_prompt_owner(START)
        self.assertEqual(self.tick(START).returncode, 0)
        alerts = self.prompt_followups()
        self.assertEqual([item["to"] for item in alerts], ["user"])
        values = self.last_alert_values()
        self.assertEqual(values["since"], "09:00 PDT")
        self.assertIn("b1e4yc8b9.txt", values["request"])
        # The same prompt gets no second alert.
        self.assertEqual(self.tick(START + 60).returncode, 0)
        self.assertEqual(self.tick(START + 900).returncode, 0)
        self.assertEqual(len(self.prompt_followups()), 1)
        # The call is answered and the next call waits at a new prompt, with herdr blocked the whole time:
        # the first alert is retired, and the new prompt gets its own alert.
        _ = transcript.write_text(tool_call("Bash", DELETE_CALL, made) + tool_result()
                                  + tool_call("Bash", DELETE_CALL, START + 950, "toolu_2"))
        self.assertEqual(self.tick(START + 960).returncode, 0)
        self.assertEqual(self.prompt_followups()[1:], [RETIRE])
        self.tell_prompt_owner(START + 1020)
        self.assertEqual(self.tick(START + 1020).returncode, 0)
        values = self.last_alert_values()
        self.assertEqual((len(self.prompt_followups()), self.prompt_followups()[-1]["key"], values["since"]), (3, PROMPT_KEY, "12:15 PDT"))
        self.assertEqual(len(self.prompt_notices()), 2)

    def test_a_prompt_herdr_reports_idle_is_blocked_on_the_first_pass(self) -> None:
        """rca 261114-1: herdr reported the pane idle for 10 h while its screen showed the prompt."""
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        _ = transcript.write_text(tool_call("Bash", DELETE_CALL, START - 3 * 3600))
        self.panes["unit-one"].update(agent_status="idle", pane=OUTSIDE_PROMPT)
        self.tell_prompt_owner(START)
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("inspected showrunner/unit-one: permission prompt", result.stdout)
        self.assertEqual([item["to"] for item in self.prompt_followups()], ["user"])
        self.assertFalse(any(item["key"].endswith(":bump") for item in self.sent()))

    def test_the_usage_limit_menu_is_no_permission_prompt(self) -> None:
        """rca 261212-1: herdr reads the weekly limit menu as blocked; it got a prompt alert and an rca case."""
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        stamp = datetime.fromtimestamp(START - 60, ZoneInfo("UTC")).isoformat().replace("+00:00", "Z")
        limit = "You've hit your weekly limit · resets Dec 15, 12am (America/New_York)"
        _ = transcript.write_text(tool_call("Bash", DELETE_CALL, START - 600) + tool_result() + json.dumps({
            "type": "assistant", "uuid": "limit-entry", "timestamp": stamp, "isApiErrorMessage": True,
            "error": "rate_limit", "message": {"model": "<synthetic>", "content": [{"type": "text", "text": limit}]},
            "apiErrorParams": {"rate_limit_info": {"rateLimitType": "seven_day"}}}) + "\n")
        self.panes["unit-one"].update(agent_status="blocked", pane=(
            f"{limit}\n\n What do you want to do?\n\n ❯ 1. Stop and wait for limit to reset\n   2. Upgrade your plan\n"))
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("permission prompt", result.stdout)
        self.assertEqual(self.prompt_followups(), [])

    def test_a_prompt_in_a_scrolled_view_is_blocked_by_its_waiting_call(self) -> None:
        """admin-console, Nov 25: its view was scrolled up, so the screen hid the dialog for 5 h."""
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        _ = transcript.write_text(tool_call("Bash", DELETE_CALL, START - 3 * 3600))
        self.panes["unit-one"].update(agent_status="done", pane=SCROLLED_VIEW)
        self.tell_prompt_owner(START)
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("inspected showrunner/unit-one: permission prompt", result.stdout)
        self.assertEqual([item["to"] for item in self.prompt_followups()], ["user"])

    def test_a_call_from_before_the_live_process_started_is_not_a_prompt(self) -> None:
        """rca 261211-1: a restart stopped queue at a Poll, and its resumed process sat idle at the composer."""
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        _ = transcript.write_text(tool_call("Poll", {}, START - 300))
        record_path = self.sessions / f"{self.unit_one_pid}.json"
        record = cast(dict[str, object], json.loads(record_path.read_text()))
        _ = record_path.write_text(json.dumps({**record, "startedAt": (START - 60) * 1000}))
        self.panes["unit-one"].update(agent_status="idle", pane=SCROLLED_VIEW)
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("permission prompt", result.stdout)
        self.assertEqual(self.prompt_followups(), [])

    def test_a_helper_call_in_an_idle_session_is_not_a_prompt(self) -> None:
        """A helper in the background runs its tools while the session is idle."""
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        _ = transcript.write_text(tool_call("Agent", {"prompt": "read"}, START - 600) + tool_result())
        helpers = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee" / "subagents"
        helpers.mkdir(parents=True)
        _ = (helpers / "agent-one.jsonl").write_text(tool_call("Bash", DELETE_CALL, START - 300, "toolu_2"))
        self.panes["unit-one"].update(agent_status="done", pane=SCROLLED_VIEW)
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("permission prompt", result.stdout)
        self.assertEqual(self.prompt_followups(), [])

    def prompt_state(self) -> Path:
        return self.watches["unit-one"].prompt_path

    def stage_priority_prompt(self, name: str = "unit-one", *, command: str = TOP_PRIORITY_COMMAND,
                              at: float = START, tool: str = "toolu_priority", transcript: bool = True,
                              auto: bool = False) -> Path:
        _ = self.watch_settings(prompt_grace_seconds="120")
        waiting = AUTO_DENY_NOTICE if auto else ""
        shown = command.replace("\n", "\n   ")
        pane = f" Bash command\n\n   {shown}\n\n{waiting} Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"
        self.panes[name].update(pane=pane, agent_status="blocked", proved_input=1)
        path = self.projects / "project" / f"{unit_session(name)}.jsonl"
        _ = path.write_text(tool_call("Bash", {"command": command}, at, tool) if transcript else "{}\n")
        return path

    def priority_delay(self) -> float:
        return stall_watch.prompt_alert_seconds() + stall_watch.prompt_grace_seconds()

    def priority_escapes(self) -> list[list[str]]:
        return [args for args in fake_unit_host.calls(self.environment) if args[-1:] == ["Escape"]]

    def priority_messages(self) -> list[dict[str, str]]:
        return [item for item in self.sent() if item["key"].startswith("stall-watch:top-priority:")]

    def test_top_priority_prompt_waits_for_the_full_stall_time(self) -> None:
        _ = self.stage_priority_prompt()
        at = START + self.priority_delay() - 1
        result = self.tick(at)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "stall-watch: unit-one: top priority prompt: stall delay has not elapsed\n")
        record, = (self.state / "top-priority").glob("*.json")
        saved = stall_watch.read_top_priority_attempt(record)
        self.assertEqual((saved.get("last_skip", ""), saved.get("last_skip_at")), ("stall delay has not elapsed", at))
        self.assertIn(TOP_PRIORITY_COMMAND, saved.get("last_screen", ""))
        self.assertEqual(self.priority_escapes(), [])
        self.assertEqual(self.sent(), [])

    def test_top_priority_prompt_refuses_once_at_the_stall_time(self) -> None:
        self.states["unit-one"] = "run-finished"
        name = "priority-owner"
        _ = self.unit(name)
        session = unit_session(name)
        producer = fixture_member("producer", name=name, runtime_id=session)
        priority = staff.set_producer_top_item(producer.id, staff.TopItem(2)).top_item
        path = self.stage_priority_prompt(name)
        at = START + self.priority_delay()
        with mock.patch.object(herdr, "check_target", wraps=herdr.check_target) as target:
            result = self.tick(at)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.priority_escapes(), [["--session", "agents", "pane", "send-keys", "w2:p1", "Escape"]])
        target.assert_called_once()
        self.assertEqual(target.call_args.args, (session,))
        self.assertEqual(target.call_args.kwargs["text"], "Do you want to proceed?")
        self.assertEqual(self.sent(), [])
        rejected_tool(path)
        self.panes[name].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(at + 1).returncode, 0)
        caller, push = self.sent()
        self.assertEqual((caller["to"], push["to"]), (f"session:{session}", "user"))
        self.assertEqual(caller["key"], push["key"])
        self.assertEqual((push["text-id"], push["need"]), ("stall_watch.top_priority_refused", "note"))
        owner = staff.authority_snapshot().by_id(producer.id)
        assert owner is not None
        self.assertEqual(owner.top_item, priority)

    def test_top_priority_prompt_sends_nothing_again_on_the_next_tick(self) -> None:
        path = self.stage_priority_prompt()
        at = START + self.priority_delay()
        self.assertEqual(self.tick(at).returncode, 0)
        self.assertEqual(self.sent(), [])
        rejected_tool(path)
        self.panes["unit-one"].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(at + 1).returncode, 0)
        original = self.sent()
        self.assertEqual(len(original), 2)
        self.assertEqual(self.tick(at + 60).returncode, 0)
        self.assertEqual(self.sent(), original)
        self.assertEqual(len(self.priority_escapes()), 1)
        self.assertEqual(list((self.state / "top-priority").glob("*.json")), [])
        self.assertEqual(self.tick(at + 61).returncode, 0)
        self.assertEqual(self.priority_messages(), original)

    def test_top_priority_notice_requires_a_before_run_escape_result(self) -> None:
        cases: tuple[dict[str, object], ...] = (
            {},
            {"toolDenialAfterRun": True, "toolDenialBeforeRun": True},
            {"toolDenialBeforeRun": True, "permissionDecision": {"source": "user_reject", "decision": "reject"}},
        )
        for index, fields in enumerate(cases):
            with self.subTest(fields=fields):
                tool = f"toolu_priority_{index}"
                at = START + index * (self.priority_delay() + 3)
                path = self.stage_priority_prompt(at=at, tool=tool)
                self.assertEqual(self.tick(at + self.priority_delay()).returncode, 0)
                block = {"type": "tool_result", "tool_use_id": tool, "is_error": True}
                with path.open("a") as transcript:
                    _ = transcript.write(json.dumps({"type": "user", "toolDenialKind": "user-rejected",
                                                     "message": {"content": [block]}, **fields}) + "\n")
                self.panes["unit-one"].update(pane=PANE, agent_status="idle")
                self.assertEqual(self.tick(at + self.priority_delay() + 1).returncode, 0)
                self.assertEqual(self.priority_messages(), [])
        self.assertEqual(len(self.priority_escapes()), len(cases))

    def test_top_priority_notice_waits_for_the_dialog_to_close(self) -> None:
        path = self.stage_priority_prompt()
        at = START + self.priority_delay()
        self.assertEqual(self.tick(at).returncode, 0)
        rejected_tool(path)
        self.assertEqual(self.tick(at + 1).returncode, 0)
        self.assertEqual(self.priority_messages(), [])
        self.panes["unit-one"].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(at + 2).returncode, 0)
        self.assertEqual(len(self.priority_messages()), 2)
        self.assertEqual(len(self.priority_escapes()), 1)

    def test_top_priority_prompt_reads_the_result_after_auto_deny(self) -> None:
        cases: tuple[tuple[dict[str, object], str, bool, bool], ...] = (
            ({}, "L1 Priority item", False, False),
            ({"toolDenialUnanswered": True, "toolDenialAfterRun": True}, "L1 Priority item", True, False),
            ({"toolDenialKind": "user-rejected", "toolDenialBeforeRun": True}, "", True, False),
            ({"toolDenialKind": "user-rejected", "toolDenialUnanswered": True}, "", True, False),
            ({"toolDenialUnanswered": True}, "", True, True),
            ({"toolDenialUnanswered": "stream-closed", "toolDenialKind": "permission-rule"}, "", True, True),
            ({"toolDenialKind": "automode-blocked"}, "", True, False),
            ({}, "<tool_use_error>Permission request timed out.</tool_use_error>", True, True),
        )
        for index, (fields, body, error, notice) in enumerate(cases):
            with self.subTest(fields=fields, body=body):
                previous = len(self.sent())
                at = START + index * (self.priority_delay() + 2)
                tool = f"toolu_priority_{index}"
                path = self.stage_priority_prompt(at=at, tool=tool, auto=True)
                self.assertEqual(self.tick(at).returncode, 0)
                self.assertEqual(len(self.sent()), previous)
                block: dict[str, object] = {"type": "tool_result", "tool_use_id": tool,
                                           "is_error": error, "content": body}
                result_entry = {"type": "user", "message": {"content": [block]}, **fields}
                with path.open("a") as transcript:
                    _ = transcript.write(json.dumps(result_entry) + "\n")
                self.panes["unit-one"].update(pane=PANE, agent_status="idle")
                result = self.tick(at + 1)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertEqual(len(self.priority_messages()), previous + (2 if notice else 0))
                self.assertEqual(self.priority_escapes(), [])
        self.assertEqual(len(self.priority_messages()), 6)
        self.assertEqual(self.sent(), self.priority_messages())
        callers = [item["text"] for item in self.priority_messages() if item["to"] != "user"]
        self.assertTrue(all(text.startswith("Claude Code refused your unanswered") for text in callers))

    def test_producer_prompt_watch_ignores_a_finished_call(self) -> None:
        self.states["unit-one"] = "run-finished"
        for name in ("priority-producer", "other-producer"):
            _ = self.unit(name)
            _ = fixture_member("producer", name=name, runtime_id=unit_session(name))
        path = self.stage_priority_prompt("priority-producer")
        self.panes["other-producer"].update(pane=PANE, agent_status="idle")
        result = self.tick(START + self.priority_delay())
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.priority_escapes(), [["--session", "agents", "pane", "send-keys", "w2:p1", "Escape"]])
        rejected_tool(path)
        self.panes["priority-producer"].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(START + self.priority_delay() + 1).returncode, 0)
        self.assertEqual([item["to"] for item in self.sent()], [f"session:{unit_session('priority-producer')}", "user"])

    def test_producer_delegate_prompt_uses_the_shared_refusal_checks(self) -> None:
        from scripts.production.delegate import DELEGATE_ASK_RULES

        self.states["unit-one"] = "run-finished"
        for name in ("delegate-producer", "other-producer"):
            _ = self.unit(name)
            _ = fixture_member("producer", name=name, runtime_id=unit_session(name))
        command = "~/.claude/scripts/lib/py ~/.claude/scripts/production/delegate.py --to builds --words 'go check Mac'"
        name = "delegate-producer"
        path = self.stage_priority_prompt(name, command=command, tool="toolu_delegate")
        self.panes[name]["pane"] = str(self.panes[name]["pane"]).replace(
            " Do you want to proceed?", f" Rule {DELEGATE_ASK_RULES[0]} from user settings says to ask.\n Do you want to proceed?"
        )
        _ = self.stage_priority_prompt("other-producer", command=f'echo "{command}"')
        due = START + self.priority_delay()
        self.assertEqual(self.tick(due - 1).returncode, 0)
        self.assertEqual(self.priority_escapes(), [])
        self.assertEqual(self.sent(), [])
        result = self.tick(due)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertCountEqual(self.priority_escapes(), [
            ["--session", "agents", "pane", "send-keys", "w2:p1", "Escape"],
            ["--session", "agents", "pane", "send-keys", "w3:p1", "Escape"],
        ])
        self.assertEqual(self.sent(), [])
        refusal = {"type": "user", "toolDenialKind": "user-rejected", "toolDenialBeforeRun": True, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_unrelated", "is_error": True}]}}
        with path.open("a") as transcript:
            _ = transcript.write(json.dumps(refusal) + "\n")
        self.panes[name].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(due + 1).returncode, 0)
        self.assertEqual(self.sent(), [])
        rejected_tool(path, "toolu_delegate")
        self.assertEqual(self.tick(due + 2).returncode, 0)
        caller, push = self.sent()
        self.assertEqual((caller["to"], push["to"]), (f"session:{unit_session('delegate-producer')}", "user"))
        self.assertEqual(caller["key"], push["key"])
        self.assertEqual(caller["text"],
                         f"stall-watch refused your delegate call to builds ({command}). "
                         + "nate did not answer the permission prompt. Do not run it again by yourself. "
                         + "Run it again only when nate asks again. Go on with your other work.")
        self.assertEqual((push["text-id"], push["need"]), ("stall_watch.delegate_refused", "note"))
        rendered = push_texts.render(push["text-id"], **self.last_alert_values())
        self.assertEqual(rendered.body, "delegate-producer tried to type your words to builds while you were away. "
                         + "The prompt was refused. delegate-producer is not stuck at the permission prompt. "
                         + "It continues to work.")
        self.assertEqual(self.tick(due + 3).returncode, 0)
        self.assertEqual(self.sent(), [caller, push])
        self.assertEqual(len(self.priority_escapes()), 2)

    def test_producer_delegate_auto_denial_sends_no_notice(self) -> None:
        self.states["unit-one"] = "run-finished"
        name = "delegate-producer"
        _ = self.unit(name)
        _ = fixture_member("producer", name=name, runtime_id=unit_session(name))
        command = "scripts/lib/py scripts/production/delegate.py --to builds --words 'go check Mac'"
        path = self.stage_priority_prompt(name, command=command, tool="toolu_delegate", auto=True)
        self.assertEqual(self.tick(START).returncode, 0)
        with path.open("a") as transcript:
            _ = transcript.write(json.dumps({
                "type": "user", "toolDenialUnanswered": True,
                "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_delegate", "is_error": True}]},
            }) + "\n")
        self.panes[name].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(START + self.priority_delay()).returncode, 0)
        self.assertEqual(self.priority_escapes(), [])
        self.assertEqual(self.sent(), [])

    def test_producer_delegate_that_ran_after_escape_sends_no_notice(self) -> None:
        self.states["unit-one"] = "run-finished"
        name = "delegate-producer"
        _ = self.unit(name)
        _ = fixture_member("producer", name=name, runtime_id=unit_session(name))
        command = "scripts/lib/py scripts/production/delegate.py --to builds --words 'go check Mac'"
        results: tuple[tuple[dict[str, object], dict[str, object]], ...] = (
            ({}, {"is_error": False}),
            ({"toolDenialKind": "user-rejected", "toolDenialAfterRun": True}, {"is_error": True}),
            ({}, {"is_error": True, "content": "The user rejected this tool use"}),
        )
        for index, (fields, outcome) in enumerate(results):
            with self.subTest(outcome=outcome, fields=fields):
                tool = f"toolu_delegate_{index}"
                start = START + index * (self.priority_delay() + 2)
                path = self.stage_priority_prompt(name, command=command, at=start, tool=tool)
                due = start + self.priority_delay()
                self.assertEqual(self.tick(due).returncode, 0)
                self.assertEqual(len(self.priority_escapes()), index + 1)
                self.assertEqual(self.sent(), [])
                block = {"type": "tool_result", "tool_use_id": tool, **outcome}
                with path.open("a") as transcript:
                    _ = transcript.write(json.dumps({"type": "user", "message": {"content": [block]}, **fields}) + "\n")
                self.panes[name].update(pane=PANE, agent_status="idle")
                self.assertEqual(self.tick(due + 1).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(list((self.state / "top-priority").glob("*.json")), [])

    def test_producer_delegate_delivery_record_suppresses_refusal_notices(self) -> None:
        self.states["unit-one"] = "run-finished"
        name = "delegate-producer"
        session = unit_session(name)
        _ = self.unit(name)
        _ = fixture_member("producer", name=name, runtime_id=session)
        words = "go check Mac"
        command = f"scripts/lib/py scripts/production/delegate.py --to builds --words '{words}'"
        uses = self.root / ".local/state/delegate/uses.jsonl"
        uses.parent.mkdir(parents=True)
        for index, delivered in enumerate((True, False)):
            with self.subTest(delivered=delivered):
                start = START + index * (self.priority_delay() + 2)
                tool = f"toolu_delegate_{index}"
                path = self.stage_priority_prompt(name, command=command, at=start, tool=tool)
                due = start + self.priority_delay()
                result = self.tick(due)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertEqual(len(self.priority_escapes()), index + 1)
                self.assertEqual(self.sent(), [])
                records = [(session, start - 1, "delivered"), (unit_session("other-producer"), due, "delivered"),
                           (session, due, "delivered" if delivered else "refused: withheld")]
                _ = uses.write_text("".join(json.dumps({
                    "time": datetime.fromtimestamp(at, UTC).isoformat(), "producer": {"session": producer},
                    "words": words, "target": {"name": "builds"}, "outcome": outcome,
                }) + "\n" for producer, at, outcome in records))
                rejected_tool(path, tool)
                self.panes[name].update(pane=PANE, agent_status="idle")
                result = self.tick(due + 1)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertEqual(len(self.sent()), 0 if delivered else 2)

    def test_other_bash_prompt_keeps_its_normal_owner_notice_and_alert(self) -> None:
        command = TOP_PRIORITY_COMMAND.split(" --id", 1)[0]
        _ = self.stage_priority_prompt(command=command)
        self.panes["unit-one"]["proved_input"] = 0
        result = self.tick(START + self.priority_delay())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.priority_escapes(), [])
        self.assertEqual(self.priority_messages(), [])
        self.assertEqual(len(self.prompt_notices()), 1)
        self.assertEqual([item["text-id"] for item in self.prompt_followups()], ["stall_watch.permission_prompt"])

    def test_top_priority_words_on_the_screen_cannot_cause_a_priority_notice(self) -> None:
        _ = self.stage_priority_prompt(transcript=False)
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + self.priority_delay()).returncode, 0)
        self.assertEqual(len(self.priority_escapes()), 1)
        self.assertEqual(self.priority_messages(), [])
        self.assertEqual(self.permission_refusals(), [])

    def permission_refusals(self) -> list[dict[str, str]]:
        return [item for item in self.sent() if item["key"].startswith("stall-watch:refused:")]

    def check_permission_refusal(self, name: str) -> None:
        path = self.stage_priority_prompt(name, command="git push")
        at = START + self.priority_delay()
        before = self.tick(at - 1)
        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertEqual(self.priority_escapes(), [])
        self.assertEqual(self.permission_refusals(), [])
        first = self.tick(at)
        self.assertEqual(first.returncode, 0, first.stderr)
        pane = f"w{self.panes[name]['id']}:p1"
        self.assertEqual(self.priority_escapes(), [["--session", "agents", "pane", "send-keys", pane, "Escape"]])
        self.assertEqual(self.tick(at + 1).returncode, 0)
        self.assertEqual(len(self.priority_escapes()), 1)
        self.assertEqual(self.permission_refusals(), [])
        rejected_tool(path)
        self.panes[name].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(at + 2).returncode, 0)
        notice, = self.permission_refusals()
        self.assertEqual((notice["to"], notice["text"]), (f"session:{unit_session(name)}", stall_watch.PROMPT_REFUSED_TEXT))
        self.assertEqual(self.priority_messages(), [])

    def test_unanswered_producer_permission_prompt_is_refused(self) -> None:
        _ = self.unit("producer-one")
        _ = fixture_member("producer", name="producer-one", runtime_id=unit_session("producer-one"))
        self.check_permission_refusal("producer-one")

    def test_unanswered_showrunner_permission_prompt_is_refused(self) -> None:
        row = self.showrunner_pane("builds", parent="showrunner")
        self.check_permission_refusal(row.name)

    def test_unanswered_unit_permission_prompt_is_refused(self) -> None:
        self.check_permission_refusal("unit-one")

    def test_unanswered_unit_permission_prompt_without_a_run_is_refused(self) -> None:
        self.states["unit-one"] = "run-finished"
        self.check_permission_refusal("unit-one")

    def test_unanswered_worker_permission_prompt_is_refused(self) -> None:
        _ = self.unit("worker-one")
        parent = unit_membership("showrunner", "unit-one")
        _ = fixture_member("worker", name="worker-one", parent=parent.id, runtime_id=unit_session("worker-one"))
        self.check_permission_refusal("worker-one")

    def test_permission_refusal_retries_the_notice_after_the_prompt_closes(self) -> None:
        path = self.stage_priority_prompt(command="git push")
        self.assertEqual(self.tick(START).returncode, 0)
        _ = self.fail_file.write_text(json.dumps([f"session:{unit_session('unit-one')}"]))
        at = START + self.priority_delay()
        self.assertEqual(self.tick(at).returncode, 0)
        self.assertEqual(self.permission_refusals(), [])
        rejected_tool(path)
        self.panes["unit-one"].update(pane=PANE, agent_status="idle")
        result = self.tick(at + 1)
        self.assertIn("permission-refused", result.stderr)
        self.assertEqual(len(self.priority_escapes()), 1)
        _ = self.fail_file.write_text("[]")
        self.assertEqual(self.tick(at + 2).returncode, 0)
        self.assertEqual(self.tick(at + 3).returncode, 0)
        first, retry = self.permission_refusals()
        self.assertEqual(first, retry)
        self.assertEqual(len(self.priority_escapes()), 1)

    def test_permission_refusal_records_the_screen_when_escape_was_already_sent(self) -> None:
        _ = self.stage_priority_prompt(command="git push")
        at = START + self.priority_delay()
        self.assertEqual(self.tick(at).returncode, 0)
        result = self.tick(at + 1)
        self.assertIn("unit-one: permission refusal: Escape already sent", result.stderr)
        saved = stall_watch.saved_prompt(self.prompt_state())
        assert saved is not None
        self.assertEqual((saved.get("last_skip"), saved.get("last_skip_at")), ("Escape already sent", at + 1))
        self.assertIn("git push", saved.get("last_screen", ""))
        self.assertEqual(len(self.priority_escapes()), 1)

    def test_codex_permission_menu_requires_approval_and_refusal_choices(self) -> None:
        question = "Would you like to run the following command?"
        menu = f"{question}\n  git push\n› 1. Yes, just this once\n  2. No, continue without running it"
        self.assertTrue(stall_watch.permission_screen(menu, claude=False))
        self.assertFalse(stall_watch.permission_screen(menu, claude=True))
        self.assertFalse(stall_watch.permission_screen(menu.rsplit("\n", 1)[0], claude=False))
        self.assertFalse(stall_watch.permission_screen(menu + "\nEnter a token", claude=False))
        self.assertTrue(stall_watch.permission_screen(menu + "\n[Esc] Cancel", claude=False))
        self.assertFalse(stall_watch.permission_screen(menu + "\n› Next prompt\n[Esc] Cancel", claude=False))
        patch_menu = ("Would you like to make the following edits?\n  fixture.py\n"
                      + "› 1. Yes, proceed (y)\n  2. Yes, and don't ask again for these files\n"
                      + "  3. No, and tell Codex what to do differently\nPress enter to confirm or esc to cancel")
        self.assertTrue(stall_watch.permission_screen(patch_menu, claude=False))

    def test_codex_permission_grant_menu_uses_the_installed_labels(self) -> None:
        menu = ("Would you like to grant these permissions?\n"
                + "  Requested permissions: read `fixture.py`\n"
                + "› 1. Yes, grant these permissions for this turn (y)\n"
                + "  2. Yes, grant for this turn with strict auto review (r)\n"
                + "  3. Yes, grant these permissions for this session\n"
                + "  4. No, continue without permissions\n"
                + "Press enter to confirm or esc to cancel")
        self.assertTrue(stall_watch.permission_screen(menu, claude=False))
        self.assertFalse(stall_watch.permission_screen(menu.split("  4.", 1)[0], claude=False))

    def test_codex_approval_ids_distinguish_identical_dialogs(self) -> None:
        session = unit_session("unit-one")
        home = Path(self.environment["CODEX_HOME"]) / "sessions"
        home.mkdir(parents=True)
        transcript = home / f"rollout-fixture-{session}.jsonl"
        prompt_path = self.root / "codex.prompt.json"

        def observe(approval: str, at: float) -> stall_watch.PromptWait:
            record = {"type": "event_msg", "timestamp": datetime.fromtimestamp(at, ZoneInfo("UTC")).isoformat(),
                      "payload": {"type": "exec_approval_request", "call_id": "same-tool", "approval_id": approval}}
            with transcript.open("a") as file:
                _ = file.write(json.dumps(record) + "\n")
            call = stall_watch.codex_pending_tool(session, transcript)
            assert call is not None
            self.assertEqual((call.id, call.approval_id), ("same-tool", approval))
            return stall_watch.read_prompt(prompt_path, at, session, "codex", at, call, screen="same-screen")

        first = observe("approval-1", START)
        first["escaped"] = True
        stall_watch.save_prompt(prompt_path, first)
        second = observe("approval-2", START + 1)
        self.assertEqual((second["tool"], second["since"]), ("approval-2", START + 1))
        self.assertFalse(second.get("escaped"))

    def test_codex_changed_dialog_without_an_approval_id_starts_a_new_attempt(self) -> None:
        path = self.root / "codex.prompt.json"
        session = unit_session("unit-one")
        call = stall_watch.PendingTool("same-tool", "Codex approval", {}, START)
        first = stall_watch.read_prompt(path, START, session, "codex", START, call, screen="first", claude=False)
        first["escaped"] = True
        stall_watch.save_prompt(path, first)
        same = stall_watch.read_prompt(path, START + 1, session, "codex", START + 1, call, screen="first", claude=False)
        self.assertTrue(same.get("escaped"))
        new = stall_watch.read_prompt(path, START + 2, session, "codex", START + 2, call, screen="second", claude=False)
        self.assertFalse(new.get("escaped"))
        self.assertEqual((new["tool"], new.get("screen"), new["since"]), ("same-tool", "second", START + 2))
        stall_watch.save_prompt(path, new)
        next_tick = stall_watch.read_prompt(path, START + 3, session, "codex", START + 3, call, screen="second",
                                           claude=False)
        self.assertEqual(next_tick["since"], START + 2)

    def test_changed_codex_dialog_waits_the_full_delay_after_alert_retirement(self) -> None:
        watch = self.watches["unit-one"]
        session = unit_session("unit-one")
        call = stall_watch.PendingTool("same-tool", "Codex approval", {}, START)
        menu = ("Would you like to run the following command?\n  {command}\n"
                + "› 1. Yes, proceed\n  2. No, continue without running it\n")
        pending: list[stall_watch.Delivery] = []
        observed = START + 300
        deadline = time.monotonic() + 5
        limits = stall_watch.SenderLimits(2, 1)
        place = herdr.HerdrPlace("agents", "w1:p1")

        def queue(command: str, at: float) -> None:
            stall_watch.queue_prompt(watch, stall_watch.NoPromptRecipient(), menu.format(command=command),
                                     session, at, at, ZoneInfo("UTC"), 60, 120, pending,
                                     place=place, pid=0, deadline=deadline, claude=False, alerts=False)

        with (mock.patch.object(stall_watch, "codex_pending_tool", return_value=call),
              mock.patch.object(stall_watch, "refuse_permission_prompt", return_value=True) as refuse):
            queue("git status", START)
            previous = stall_watch.saved_prompt(watch.prompt_path)
            assert previous is not None
            previous["alerted"] = previous["escaped"] = True
            stall_watch.save_prompt(watch.prompt_path, previous)

            queue("git diff", observed)
            retire, = pending
            self.assertEqual(retire.kind, "retire")
            with redirect_stderr(io.StringIO()):
                stall_watch.send_all([retire._replace(command=[sys.executable, "-c", "raise SystemExit(1)"])],
                                     observed, limits=limits)
            pending.clear()
            queue("git diff", observed + 20)
            retire, = pending
            stall_watch.send_all([retire._replace(command=[sys.executable, "-c", "pass"])],
                                 observed + 20, limits=limits)
            pending.clear()

            new = stall_watch.saved_prompt(watch.prompt_path)
            assert new is not None
            self.assertEqual((new["created"], new["since"], new["alerted"]), (observed, observed, False))
            self.assertFalse(new.get("escaped"))
            queue("git diff", observed + 179)
            refuse.assert_not_called()
            queue("git diff", observed + 180)
            refuse.assert_called_once()

    def test_codex_refusal_result_matches_the_approval_and_precedes_execution(self) -> None:
        transcript = self.root / "codex.jsonl"
        call = {"type": "function_call", "call_id": "call"}
        first = {"type": "exec_approval_request", "call_id": "call", "approval_id": "first"}
        second = {**first, "approval_id": "second"}
        result = {"type": "exec_command_end", "call_id": "call", "status": "declined", "exit_code": -1}
        begin = {"type": "exec_command_begin", "call_id": "call"}
        verdict = stall_watch.TopPriorityResult
        for events, wanted, expected in (
            ((call, first, result, second), "second", None),
            ((call, first, second, result), "first", verdict.OTHER),
            ((call, first, second, result), "second", verdict.REFUSED),
            ((call, first, begin, second, result), "second", verdict.OTHER),
        ):
            with self.subTest(wanted=wanted, events=events):
                _ = transcript.write_text("".join(json.dumps({"payload": event}) + "\n" for event in events))
                self.assertIs(stall_watch.codex_permission_result(transcript, "call", wanted), expected)

    def test_codex_patch_refusal_requires_a_structured_decline_before_apply(self) -> None:
        transcript = self.root / "codex.jsonl"
        call = {"type": "custom_tool_call", "call_id": "edit"}
        approval = {"type": "apply_patch_approval_request", "call_id": "edit"}
        decline = {"type": "patch_apply_end", "call_id": "edit", "status": "declined", "success": False}
        completed = {"type": "item_completed", "item": {"type": "file_change", "id": "edit", "status": "declined"}}
        verdict = stall_watch.TopPriorityResult
        for events, expected in (
            ((decline,), verdict.REFUSED),
            ((completed,), verdict.REFUSED),
            (({**decline, "call_id": "other"},), None),
            (({**decline, "status": "failed"},), verdict.OTHER),
            (({**decline, "success": True},), verdict.OTHER),
            (({"type": "patch_apply_begin", "call_id": "edit"}, decline), verdict.OTHER),
        ):
            with self.subTest(events=events):
                _ = transcript.write_text("".join(json.dumps({"payload": event}) + "\n"
                                                  for event in (call, approval, *events)))
                self.assertIs(stall_watch.codex_permission_result(transcript, "edit", ""), expected)

    def test_permission_refusal_rejects_a_different_visible_dialog(self) -> None:
        for index, command in enumerate(("git push", TOP_PRIORITY_COMMAND)):
            with self.subTest(command=command):
                at = START + index * (self.priority_delay() + 3)
                _ = self.stage_priority_prompt(command=command, at=at, tool=f"toolu_{index}")
                with mock.patch.object(stall_watch, "visible_permission", return_value=BASH_PROMPT):
                    result = self.tick(at + self.priority_delay())
                self.assertIn("the permission prompt changed before the key press", result.stderr)
                self.assertEqual(self.priority_escapes(), [])
                self.assertEqual(self.permission_refusals(), [])
                self.assertEqual(self.priority_messages(), [])

    def test_permission_refusal_refuses_an_edit_to_token_py(self) -> None:
        path = self.stage_priority_prompt(command="git push")
        self.panes["unit-one"]["pane"] = EDIT_PROMPT.replace("panes.py", "token.py")
        _ = path.write_text(tool_call("Edit", {"file_path": "/tmp/token.py"}, START, "toolu_priority"))
        at = START + self.priority_delay()
        self.assertEqual(self.tick(at).returncode, 0)
        self.assertEqual(len(self.priority_escapes()), 1)
        rejected_tool(path)
        self.assertEqual(self.tick(at + 1).returncode, 0)
        self.assertEqual(self.permission_refusals(), [])
        self.panes["unit-one"].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(at + 2).returncode, 0)
        self.assertEqual(len(self.permission_refusals()), 1)

    def test_producer_priority_credential_skip_saves_the_reason_without_the_field(self) -> None:
        _ = self.unit("priority-producer")
        _ = fixture_member("producer", name="priority-producer", runtime_id=unit_session("priority-producer"))
        _ = self.stage_priority_prompt("priority-producer")
        at = START + self.priority_delay()
        self.assertEqual(self.tick(at - 1).returncode, 0)
        path, = (self.state / "top-priority").glob("*.json")
        self.assertIn("last_screen", stall_watch.read_top_priority_attempt(path))
        self.panes["priority-producer"]["pane"] = "Enter your GitHub token: fixture-token-value\n[Esc] Cancel"
        result = self.tick(at)
        self.assertIn("stall-watch: priority-producer: top priority prompt: pane shows a credential prompt", result.stderr)
        path, = (self.state / "top-priority").glob("*.json")
        saved = stall_watch.read_top_priority_attempt(path)
        self.assertEqual((saved.get("last_skip"), saved.get("last_skip_at")),
                         ("pane shows a credential prompt", at))
        self.assertNotIn("last_screen", saved)
        self.assertNotIn("fixture-token-value", path.read_text())
        self.assertEqual(self.priority_escapes(), [])

    def test_permission_refusal_sends_no_keys_to_credential_prompts(self) -> None:
        _ = self.stage_priority_prompt(command="git push")
        dialog = str(self.panes["unit-one"]["pane"])
        for index, question in enumerate(("Enter passphrase for key '/tmp/id':", "[sudo] password for agent:",
                                          "Paste your token:", "API token: fixture-input")):
            with self.subTest(question=question):
                self.panes["unit-one"]["pane"] = (dialog.replace(" ❯ 1.", question + "\n ❯ 1.") if index == 0
                                                  else dialog + question + "\n[Esc] Cancel")
                result = self.tick(START + self.priority_delay() + index)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("pane shows a credential prompt", result.stderr)
                saved = stall_watch.saved_prompt(self.prompt_state())
                assert saved is not None
                self.assertEqual(saved.get("last_skip_at"), START + self.priority_delay() + index)
                self.assertEqual(saved.get("last_skip"), "pane shows a credential prompt")
                self.assertNotIn("last_screen", saved)
                self.assertEqual(self.priority_escapes(), [])
                self.assertEqual(self.permission_refusals(), [])

    def test_permission_refusal_rechecks_for_a_credential_prompt(self) -> None:
        _ = self.stage_priority_prompt(command="git push")
        dialog = str(self.panes["unit-one"]["pane"])
        visible = dialog + "Password: fixture-value\ncontinued-value\n[Esc] Cancel\n"
        with mock.patch.object(stall_watch, "visible_permission", return_value=visible):
            result = self.tick(START + self.priority_delay())
        self.assertIn("the permission prompt changed before the key press", result.stderr)
        self.assertIn("pane shows a credential prompt", result.stderr)
        saved = stall_watch.saved_prompt(self.prompt_state())
        assert saved is not None
        self.assertNotIn("last_screen", saved)
        self.assertNotIn("fixture-value", self.prompt_state().read_text())
        self.assertNotIn("continued-value", self.prompt_state().read_text())
        self.assertEqual(self.priority_escapes(), [])
        self.assertEqual(self.permission_refusals(), [])

    def test_wrapped_bash_command_matches_the_visible_dialog(self) -> None:
        for index, command in enumerate(("git push origin target", TOP_PRIORITY_COMMAND)):
            with self.subTest(command=command):
                at = START + index * (self.priority_delay() + 1)
                _ = self.stage_priority_prompt(command=command, at=at, tool=f"toolu_wrapped_{index}")
                joined_pane = str(self.panes["unit-one"]["pane"])
                wrapped = joined_pane.replace(command, command[:10] + "\n   " + command[10:])

                def read(place: unit_lookup.Place, lines: int, *, joined: bool, ansi: bool = False,
                         deadline: float) -> str:
                    if lines == stall_watch.PROMPT_LINES and not joined:
                        return wrapped
                    return read_place(place, lines, joined=joined, ansi=ansi, deadline=deadline)

                with (mock.patch.object(stall_watch, "read_place", side_effect=read),
                      mock.patch.object(stall_watch, "visible_permission", return_value=wrapped)):
                    result = self.tick(at + self.priority_delay())
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertEqual(len(self.priority_escapes()), index + 1)

    def test_wrapped_bash_approval_choice_is_part_of_the_menu(self) -> None:
        _ = self.stage_priority_prompt()
        pane = str(self.panes["unit-one"]["pane"]).replace(
            "   2. No\n", "   2. Yes, and do not ask again for\n      this command\n   3. No\n")
        self.assertTrue(stall_watch.permission_screen(pane, claude=True))
        self.assertFalse(stall_watch.permission_screen(pane + "❯ Continue\n", claude=True))
        self.assertFalse(stall_watch.permission_screen(pane + "\n      Other input\n", claude=True))
        self.assertFalse(stall_watch.permission_screen(pane + "[Esc] Cancel\n      Other input\n", claude=True))
        self.panes["unit-one"]["pane"] = pane
        result = self.tick(START + self.priority_delay())
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(len(self.priority_escapes()), 1)

    def test_top_priority_attempt_keeps_only_the_latest_skip_and_screen(self) -> None:
        self.states["unit-one"] = "run-finished"
        name = "priority-producer"
        _ = self.unit(name)
        _ = fixture_member("producer", name=name, runtime_id=unit_session(name))
        _ = self.stage_priority_prompt(name)
        at = START + self.priority_delay()
        valid = str(self.panes[name]["pane"])
        wrong = ("\x1b[2molder pane line\x1b[22m\n" * stall_watch.PROMPT_LINES
                 + "\x1b[1mBash command\x1b[22m\n incomplete prompt\n")
        self.panes[name].update(pane=wrong, agent_status="blocked")
        result = self.tick(at)
        self.assertEqual(result.returncode, 0)
        self.assertIn("Bash prompt layout missing", result.stderr)
        path, = (self.state / "top-priority").glob("*.json")
        saved = stall_watch.read_top_priority_attempt(path)
        self.assertEqual(saved.get("last_skip", ""), "Bash prompt layout missing")
        self.assertEqual(saved.get("last_skip_at"), at)
        self.assertNotIn("last_screen", saved)

        self.panes[name].update(pane=PANE, agent_status="working")
        result = self.tick(at + 1)
        self.assertIn("producer pane is not blocked", result.stderr)
        saved = stall_watch.read_top_priority_attempt(path)
        self.assertEqual((saved.get("last_skip", ""), saved.get("last_skip_at")), ("producer pane is not blocked", at + 1))

        self.panes[name].update(pane=valid, agent_status="blocked")
        with mock.patch.object(herdr, "check_target", return_value=False):
            result = self.tick(at + 2)
        self.assertIn("would send keys to an unproved target", result.stderr)
        saved = stall_watch.read_top_priority_attempt(path)
        self.assertIn("would send keys to an unproved target", saved.get("last_skip", ""))
        self.assertEqual(saved.get("last_skip_at"), at + 2)
        self.assertEqual(self.priority_escapes(), [])

    def test_top_priority_refusal_rechecks_the_prompt_before_pressing_escape(self) -> None:
        _ = self.stage_priority_prompt()
        def read(place: unit_lookup.Place, lines: int, *, joined: bool, ansi: bool = False, deadline: float) -> str:
            if lines == stall_watch.PROMPT_LINES:
                return BASH_PROMPT
            return read_place(place, lines, joined=joined, ansi=ansi, deadline=deadline)

        with mock.patch.object(stall_watch, "read_place", side_effect=read):
            result = self.tick(START + self.priority_delay())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("the permission prompt changed before the key press", result.stderr)
        path, = (self.state / "top-priority").glob("*.json")
        saved = stall_watch.read_top_priority_attempt(path)
        self.assertNotIn("last_screen", saved)
        self.assertIn("screen does not match", saved.get("last_skip", ""))
        self.assertEqual(self.priority_escapes(), [])
        self.assertEqual(self.sent(), [])

    def test_top_priority_refusal_requires_the_displayed_command(self) -> None:
        transcript = self.stage_priority_prompt()
        description = "Set the top priority item"
        _ = transcript.write_text(tool_call("Bash", {"command": TOP_PRIORITY_COMMAND, "description": description},
                                           START, "toolu_priority"))
        question = "\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"
        at = START + self.priority_delay()
        for unrelated in (f"   git status\n   Inspect before {TOP_PRIORITY_COMMAND}\n",
                          f"   {TOP_PRIORITY_COMMAND.replace('--id L1', '--id L2')}\n   {description}\n"):
            with self.subTest(unrelated=unrelated):
                self.panes["unit-one"].update(pane=f" Bash command\n\n{unrelated}{question}")
                self.assertEqual(self.tick(at).returncode, 0)
                self.assertEqual(self.priority_escapes(), [])
                self.assertEqual(self.sent(), [])
        self.panes["unit-one"].update(
            pane=f" Bash command\n\n   \x1b[2m{description}\x1b[22m\n   {TOP_PRIORITY_COMMAND}\n{question}")
        self.assertEqual(self.tick(at).returncode, 0)
        self.assertEqual(len(self.priority_escapes()), 1)
        self.assertEqual(self.priority_messages(), [])

    def test_top_priority_refusal_rejects_the_command_in_the_description(self) -> None:
        transcript = self.stage_priority_prompt()
        description = "git status"
        _ = transcript.write_text(tool_call("Bash", {"command": TOP_PRIORITY_COMMAND, "description": description},
                                           START, "toolu_priority"))
        question = "\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"
        at = START + self.priority_delay()
        faint = f"\x1b[2m{TOP_PRIORITY_COMMAND}\x1b[22m"
        for first, second in ((faint, description), (description, faint)):
            with self.subTest(first=first):
                self.panes["unit-one"].update(pane=f" Bash command\n\n   {first}\n   {second}\n{question}")
                self.assertEqual(self.tick(at).returncode, 0)
                self.assertEqual(self.priority_escapes(), [])
                self.assertEqual(self.priority_messages(), [])
        self.panes["unit-one"].update(
            pane=f" Bash command\n\n   \x1b[2m{description}\x1b[22m\n   {TOP_PRIORITY_COMMAND}\n{question}")
        self.assertEqual(self.tick(at).returncode, 0)
        self.assertEqual(len(self.priority_escapes()), 1)

    def test_top_priority_refusal_ignores_both_lines_of_the_auto_deny_banner(self) -> None:
        _ = self.stage_priority_prompt(auto=True)
        pane = self.panes["unit-one"]
        pane["pane"] = str(pane["pane"]).replace("an unattended session.\n", "an\n   unattended session.\n")
        self.assertEqual(self.tick(START + self.priority_delay()).returncode, 0)
        self.assertEqual(len(self.priority_escapes()), 1)
        self.assertEqual(self.priority_messages(), [])

    def test_top_priority_refusal_reads_the_auto_mode_rule_and_countdown(self) -> None:
        command = ("~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py "
                   + 'top-priority --id L2919 --user-words "Make this repair our priority."')
        self.assertEqual(len(command), 135)
        description = "Set the top priority item"
        rule = "Bash(*the_list.py top-priority*--id*)"
        reason = f"   Rule \x1b[1m{rule}\x1b[22m from user settings overrides auto mode.\n"
        hint = "   \x1b[2m/permissions to let auto mode decide\x1b[22m\n"
        banner = ("   ⚠ Claude Code will automatically block this request in 0:41, "
                  + "to avoid holding up an unattended session\n")
        self.states["unit-one"] = "run-finished"
        name = "priority-producer"
        _ = self.unit(name)
        _ = fixture_member("producer", name=name, runtime_id=unit_session(name))
        for index, countdown in enumerate(("", banner)):
            with self.subTest(countdown=bool(countdown)):
                at = START + index * self.priority_delay()
                tool = f"toolu_auto_{index}"
                path = self.stage_priority_prompt(name, command=command, at=at, tool=tool)
                _ = path.write_text(tool_call("Bash", {"command": command, "description": description}, at, tool))
                self.panes[name].update(pane=(
                    f" Bash command\n\n   \x1b[2m{description}\x1b[22m\n   {command}\n\n"
                    + reason + hint + countdown + "\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"))
                self.assertFalse(stall_watch.top_priority_screen(str(self.panes[name]["pane"]), "git status",
                                                                 has_description=True))
                self.assertEqual(self.tick(at + self.priority_delay()).returncode, 0)
                self.assertEqual(len(self.priority_escapes()), index + 1)

    def test_top_priority_refusal_checks_both_new_bash_prompt_layouts(self) -> None:
        description = "Change the top priority item"
        faint = f"\x1b[2m{description}\x1b[22m"
        layouts = (
            ("Do you want to proceed?", " Bash command (unsandboxed)\n\n   {command}\n\n"
             + " Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"),
            ("Run command", f"╭──────────────────╮\n│ Run command      │\n│ {faint}          │\n"
             + "│ {command}        │\n│ ❯ 1. Yes         │\n│   2. No          │\n╰──────────────────╯\n"),
            ("Run command · unsandboxed", " Run command · unsandboxed\n\n   {command}\n\n ❯ 1. Yes\n   2. No\n"),
        )
        for index, (anchor, layout) in enumerate(layouts):
            with self.subTest(anchor=anchor):
                tool = f"toolu_priority_{index}"
                transcript = self.stage_priority_prompt(tool=tool)
                if anchor == "Run command":
                    _ = transcript.write_text(tool_call(
                        "Bash", {"command": TOP_PRIORITY_COMMAND, "description": description}, START, tool))
                at = START + self.priority_delay() + index
                wrong_command = TOP_PRIORITY_COMMAND.replace("--id L1", "--id L2")
                self.panes["unit-one"].update(pane=layout.format(command=wrong_command), agent_status="working")
                self.assertEqual(self.tick(at).returncode, 0)
                self.assertEqual(len(self.priority_escapes()), index)
                self.assertEqual(self.priority_messages(), [])

                self.panes["unit-one"].update(pane=layout.format(command=TOP_PRIORITY_COMMAND))
                with mock.patch.object(herdr, "check_target", wraps=herdr.check_target) as target:
                    result = self.tick(at)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                target.assert_called_once()
                self.assertEqual(target.call_args.args, (unit_session("unit-one"),))
                self.assertEqual(target.call_args.kwargs["text"], anchor)
                self.assertEqual(len(self.priority_escapes()), index + 1)
                self.assertEqual(self.priority_messages(), [])

    def test_top_priority_refusal_matches_a_continued_command_on_screen(self) -> None:
        continued = TOP_PRIORITY_COMMAND.replace(" --id ", " \\\n  --id ")
        _ = self.stage_priority_prompt(command=continued)
        self.assertEqual(self.tick(START + self.priority_delay()).returncode, 0)
        self.assertEqual(len(self.priority_escapes()), 1)
        self.assertEqual(self.priority_messages(), [])

    def test_top_priority_refusal_retries_from_the_record_saved_before_escape(self) -> None:
        path = self.stage_priority_prompt()
        at = START + self.priority_delay()
        session = unit_session("unit-one")
        send_keys = herdr.Herdr._send_keys  # pyright: ignore[reportPrivateUsage]

        def check_record(client: herdr.Herdr, pane: str, *keys: str) -> None:
            record, = (self.state / "top-priority").glob("*.json")
            saved = stall_watch.read_top_priority_attempt(record)
            self.assertFalse(saved["refused"])
            self.assertFalse(saved["escaped"])
            self.assertEqual((saved["session"], saved["tool"], saved["command"]),
                             (session, "toolu_priority", TOP_PRIORITY_COMMAND))
            send_keys(client, pane, *keys)

        _ = self.fail_file.write_text(json.dumps([f"session:{session}", "user"]))
        with mock.patch.object(herdr.Herdr, "_send_keys", autospec=True, side_effect=check_record):
            self.assertEqual(self.tick(at).returncode, 0)
        record, = (self.state / "top-priority").glob("*.json")
        self.assertTrue(stall_watch.read_top_priority_attempt(record)["escaped"])
        self.assertEqual(self.priority_messages(), [])
        rejected_tool(path)
        self.panes["unit-one"].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(at + 1).returncode, 0)
        self.assertTrue(stall_watch.read_top_priority_attempt(record)["refused"])
        original = self.priority_messages()
        self.assertEqual(len(original), 2)
        _ = self.fail_file.write_text("[]")
        with mock.patch.object(stall_watch, "top_priority_result", side_effect=OSError("transcript unreadable")) as read:
            self.assertEqual(self.tick(at + 60).returncode, 0)
            read.assert_not_called()
        self.assertEqual(self.priority_messages(), original + original)
        self.assertEqual(len(self.priority_escapes()), 1)

    def test_top_priority_attempt_needs_refusal_proof_after_a_crash(self) -> None:
        transcript = self.stage_priority_prompt()
        at = START + self.priority_delay()
        with (mock.patch.object(herdr.Herdr, "_send_keys", side_effect=RuntimeError("watcher stopped")),
              self.assertRaisesRegex(RuntimeError, "watcher stopped")):
            _ = self.tick(at)
        record, = (self.state / "top-priority").glob("*.json")
        self.assertFalse(stall_watch.read_top_priority_attempt(record)["refused"])
        self.assertFalse(stall_watch.read_top_priority_attempt(record)["escaped"])
        self.panes["unit-one"].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(at + 1).returncode, 0)
        self.assertEqual(self.priority_messages(), [])
        old = cast(dict[str, object], json.loads(record.read_text()))
        _ = old.pop("escaped")
        dialog = {"mux": "agents", "pane": "w1:p1", "screen": "old-dialog"}
        _ = record.write_text(json.dumps({**old, "refused": True, "result_seen": True, "dialog": dialog}) + "\n")
        rejected_tool(transcript)
        self.assertEqual(self.tick(at + 2).returncode, 0)
        self.assertFalse(record.exists())
        self.assertEqual(self.priority_escapes(), [])
        self.assertEqual(self.priority_messages(), [])

    def test_top_priority_escape_precedes_the_urgent_caller_delivery(self) -> None:
        from scripts.message import send
        from scripts.message.test_send import SendTests

        path = self.stage_priority_prompt()
        arguments: list[str] = []

        def after_escape(argv: list[str]) -> None:
            self.assertEqual(len(self.priority_escapes()), 1)
            arguments.extend(argv)

        self.priority_delivery_hook = after_escape
        at = START + self.priority_delay()
        result = self.tick(at)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(arguments, [])
        rejected_tool(path)
        self.panes["unit-one"].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(at + 1).returncode, 0)
        session = unit_session("unit-one")
        self.assertEqual(arguments[arguments.index("--to") + 1], f"session:{session}")
        self.assertIn("--urgent", arguments)
        expected = (f"stall-watch refused your top priority change ({TOP_PRIORITY_COMMAND}). "
                    + "An agent can change a top priority item only while nate is present to answer the permission prompt. "
                    + "Do not run it again by yourself. Run it again only on the order of nate, when he is present. "
                    + "Go on with your other work.")
        self.assertEqual(arguments[arguments.index("--text") + 1], expected)
        fixture = SendTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.session(session, "unit-one", listen=True)
        with redirect_stdout(io.StringIO()) as output:
            code = send.main([*arguments, "--here"])
        self.assertEqual(code, 0, output.getvalue())
        next_prompt, = fixture.relayed
        self.assertEqual(next_prompt.to, f"uds:{fixture.root / (session + '.sock')}")
        self.assertTrue(next_prompt.urgent)
        self.assertIn(expected, send.agent_text(next_prompt, via_relay=True))

    def showrunner_pane(self, name: str, *, parent: str = "") -> staff.StaffRow:
        """Use the existing pane fixture with a showrunner staff row."""
        self.states["unit-one"] = "run-finished"
        _ = self.unit(name)
        return fixture_member("showrunner", name=name, runtime_id=unit_session(name),
                              parent=showrunner_relationship(parent).id if parent else staff.StaffRoot())

    def check_showrunner_prompt(self, row: staff.StaffRow, *, parent_address: str = "") -> None:
        _ = self.watch_settings(prompt_grace_seconds="120")
        self.panes[row.name].update(agent_status="idle", pane=EDIT_PROMPT)
        for offset in (0, 59, 60, 179, 180, 240):
            with self.subTest(seconds=offset):
                result = self.tick(START + offset)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"inspected showrunner {row.name}: permission prompt", result.stdout)
                notices = self.prompt_notices()
                self.assertEqual([item["to"] for item in notices],
                                 [parent_address] if parent_address and offset >= 60 else [])
                self.assertEqual([item["to"] for item in self.prompt_followups()],
                                 ["user"] if offset >= 180 else [])
        if parent_address:
            self.assertIn(f"Showrunner {row.name} waits at a permission prompt", self.prompt_notices()[0]["text"])
        self.assertEqual(self.last_alert_values()["unit"], row.name)
        self.assertEqual(self.prompt_followups()[0]["key"], host_prompt_key(row.id))
        case = cast(dict[str, object], json.loads((self.root / "state/message/rca/261006-1.json").read_text()))
        self.assertEqual((case["session"], case["kind"], case["alert_key"]),
                         (row.name, "prompt", host_prompt_key(row.id)))

    def test_child_showrunner_prompt_tells_parent_and_alerts_user_after_grace(self) -> None:
        row = self.showrunner_pane("builds", parent="showrunner")
        parent = showrunner_relationship("showrunner")
        self.check_showrunner_prompt(row, parent_address=f"session:{parent.current_session}")

    def test_top_level_showrunner_prompt_alerts_user_after_grace(self) -> None:
        row = self.showrunner_pane("builds")
        self.check_showrunner_prompt(row)

    def test_cleared_showrunner_prompt_retires_its_key(self) -> None:
        row = self.showrunner_pane("builds")
        self.panes[row.name]["pane"] = EDIT_PROMPT
        for offset in (0, 60):
            result = self.tick(START + offset)
            self.assertEqual(result.returncode, 0, result.stderr)
        key = host_prompt_key(row.id)
        path = self.state / f"{row.id}.prompt.json"
        self.assertEqual([item["key"] for item in self.prompt_followups()], [key])
        self.assertTrue(path.exists())
        self.panes[row.name]["pane"] = PANE
        result = self.tick(START + 120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.prompt_followups()[1:], [{**RETIRE, "key": key}])
        self.assertFalse(path.exists())

    def test_scrolled_showrunner_pane_keeps_its_alert_while_its_call_waits(self) -> None:
        row = self.showrunner_pane("builds")
        transcript = self.projects / "project" / f"{row.current_session}.jsonl"
        call = tool_call("Bash", {"command": "pwd"}, START - 120)
        _ = transcript.write_text(call)
        self.panes[row.name]["pane"] = OUTSIDE_PROMPT
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        key = host_prompt_key(row.id)
        self.assertEqual([item["key"] for item in self.prompt_followups()], [key])
        self.panes[row.name].update(pane=SCROLLED_VIEW, agent_status="done")
        result = self.tick(START + 60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"inspected showrunner {row.name}: permission prompt", result.stdout)
        self.assertEqual([item["key"] for item in self.prompt_followups()], [key])
        _ = transcript.write_text(call + tool_result())
        result = self.tick(START + 120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.prompt_followups()[1:], [{**RETIRE, "key": key}])

    def test_wrapped_showrunner_prompt_alerts_and_retires_when_it_clears(self) -> None:
        row = self.showrunner_pane("builds")
        _ = staff.set_doc(row.id, staff.WrappedDoc(local_machine(), self.root / "builds-wrapped.md"))
        self.panes[row.name]["pane"] = EDIT_PROMPT
        for offset in (0, 60):
            result = self.tick(START + offset)
            self.assertEqual(result.returncode, 0, result.stderr)
        key = host_prompt_key(row.id)
        self.assertEqual([item["key"] for item in self.prompt_followups()], [key])
        self.panes[row.name]["pane"] = PANE
        result = self.tick(START + 120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.prompt_followups()[1:], [{**RETIRE, "key": key}])
        self.assertFalse((self.state / f"{row.id}.prompt.json").exists())

    def test_showrunner_retirement_write_error_does_not_skip_unit_discovery(self) -> None:
        row = fixture_member("showrunner", name="builds")
        self.state.mkdir()
        path = self.state / f"{row.id}.prompt.json"
        stall_watch.save_prompt(path, stall_watch.PromptWait(
            session_id=row.current_session, created=START - 60, key=host_prompt_key(row.id),
            since=START - 60, alerted=True, tool="", retiring=False))
        before = path.read_bytes()
        save_prompt = stall_watch.save_prompt

        def fail_showrunner_save(target: Path, prompt: stall_watch.PromptWait) -> None:
            if target == path:
                raise PermissionError("fixture cannot write the retirement")
            save_prompt(target, prompt)

        with mock.patch.object(stall_watch, "save_prompt", fail_showrunner_save):
            result = self.tick(START)
        self.assertIn("showrunner builds: retire prompt: fixture cannot write the retirement", result.stderr)
        self.assertIn("inspected showrunner/unit-one: fresh", result.stdout)
        self.assertEqual(path.read_bytes(), before)

    def test_unit_and_showrunner_with_same_name_and_command_open_separate_cases(self) -> None:
        showrunner = self.showrunner_pane("builds")
        unit = unit_membership("showrunner", "unit-one")
        _ = staff.rename(unit.id, showrunner.name)
        self.states["unit-one"] = "running"
        command = "cat note.txt"
        for name in ("unit-one", showrunner.name):
            self.panes[name]["pane"] = BASH_PROMPT
            transcript = self.projects / "project" / f"{unit_session(name)}.jsonl"
            _ = transcript.write_text(tool_call("Bash", {"command": command}, START - 60))
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        cases = [cast(dict[str, object], json.loads(path.read_text()))
                 for path in (self.root / "state/message/rca").glob("*.json")]
        self.assertCountEqual([(case["session"], case["commands"], case["alert_key"], case.get("showrunner_id"))
                               for case in cases],
                              [("builds", [command], host_prompt_key(unit.id), None),
                               ("builds", [command], host_prompt_key(showrunner.id), showrunner.id)])

    def test_delayed_retirement_on_one_host_preserves_the_other_hosts_alerts(self) -> None:
        row = self.showrunner_pane("builds")
        self.states["unit-one"] = "running"
        for name in ("unit-one", row.name):
            self.panes[name]["pane"] = EDIT_PROMPT
        for host, offset in (("host-a", 0), ("host-b", 120)):
            with (mock.patch.object(self, "state", self.root / host),
                  mock.patch.object(stall_watch, "machine_name", return_value=host)):
                for seconds in (offset, offset + 60):
                    result = self.tick(START + seconds)
                    self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.prompt_followups()), 4)
        host_b_tags = {pushover.push_tag(item["key"]) for item in self.prompt_followups()[2:]}
        self.assertEqual(len(host_b_tags), 2)
        for name in ("unit-one", row.name):
            self.panes[name]["pane"] = PANE
        with (mock.patch.object(self, "state", self.root / "host-a"),
              mock.patch.object(stall_watch, "machine_name", return_value="host-a")):
            result = self.tick(START + 240)
            self.assertEqual(result.returncode, 0, result.stderr)
        active_tags: set[str] = set()
        for item in self.prompt_followups():
            tag = pushover.push_tag(item["key"])
            if item.get("command") == "retire":
                active_tags.discard(tag)
            else:
                active_tags.add(tag)
        self.assertEqual(len(self.prompt_followups()), 6)
        self.assertEqual(active_tags, host_b_tags)

    def test_idle_showrunner_without_prompt_gets_no_alert_or_bump(self) -> None:
        row = self.showrunner_pane("builds")
        for offset in (0, 600):
            with self.subTest(seconds=offset):
                result = self.tick(START + offset)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"inspected showrunner {row.name}: no permission prompt", result.stdout)
        self.assertEqual(self.sent(), [])
        self.assertFalse((self.state / f"{row.id}.json").exists())
        self.assertFalse((self.state / f"{row.id}.prompt.json").exists())

    def alerted_at_a_prompt(self) -> None:
        """A zero-grace fixture tells the owner and alerts at the same threshold."""
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        self.tell_prompt_owner(START + 60)
        self.assertEqual(self.tick(START + 60).returncode, 0)
        self.assertEqual([item["key"] for item in self.prompt_followups()], [PROMPT_KEY])

    def test_a_failed_retire_is_sent_again_next_tick_and_no_new_alert_goes(self) -> None:
        self.alerted_at_a_prompt()
        _ = self.fail_file.write_text('["retire"]')
        self.panes["unit-one"].update(agent_status="idle", pane=PANE)
        failed = self.tick(START + 120)
        self.assertIn("stall-watch: retire:", failed.stderr)
        self.assertTrue(self.prompt_state().exists())
        # Blocked again while the retire still fails: the retire is sent again, and no alert.
        self.panes["unit-one"]["agent_status"] = "blocked"
        _ = self.tick(START + 180)
        _ = self.fail_file.write_text("[]")
        self.assertEqual(self.tick(START + 240).returncode, 0)
        self.assertEqual(self.prompt_followups()[1:], [RETIRE, RETIRE, RETIRE])
        self.assertFalse(self.prompt_state().exists())
        self.assertEqual(len(self.prompt_notices()), 1)

    def test_an_auto_denied_prompt_after_its_alert_retires_the_alert(self) -> None:
        self.alerted_at_a_prompt()
        self.panes["unit-one"]["pane"] = AUTO_DENY_PROMPT
        self.assertEqual(self.tick(START + 120).returncode, 0)
        self.assertEqual(self.prompt_followups()[1:], [RETIRE])
        self.assertFalse(self.prompt_state().exists())
        self.assertEqual(len(self.prompt_notices()), 1)

    def test_a_finished_run_keeps_its_prompt_alert_until_the_prompt_clears(self) -> None:
        self.alerted_at_a_prompt()
        self.states["unit-one"] = "run-finished"
        self.assertEqual(self.tick(START + 120).returncode, 0)
        self.assertEqual(self.prompt_followups()[1:], [])
        self.assertTrue(self.prompt_state().exists())

        self.panes["unit-one"].update(agent_status="idle", pane=PANE)
        self.assertEqual(self.tick(START + 180).returncode, 0)
        self.assertEqual(self.prompt_followups()[1:], [RETIRE])
        self.assertFalse(self.prompt_state().exists())
        self.assertEqual(len(self.prompt_notices()), 1)

    def test_a_stopped_owner_without_a_pane_retires_its_saved_prompt_alert(self) -> None:
        _ = copy_config_file_fixture(SCRIPT.parents[2] / "config/machines.conf", self.root / "machines.conf")
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        parent = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        row = fixture_member("test_unit", name=f"{prefix}-unit", parent=parent.id)
        started = datetime.fromtimestamp(START - 180, ZoneInfo("UTC"))
        row = staff.publish_owner(row, row.current_session, "claude", local_machine(), started_at=started)
        _ = staff.set_hold(row.id, staff.Exited(started.isoformat(), prefix, "fixture stop"))
        self.state.mkdir(exist_ok=True)
        with mock.patch.object(stall_watch, "STATE_DIR", self.state):
            watch = stall_watch.watched_staff_unit(parent.name, row.name, row)
        stall_watch.save_prompt(watch.prompt_path, stall_watch.PromptWait(
            session_id=row.current_session, created=START - 150, key=watch.prompt_key,
            since=START - 150, alerted=True, tool="tool", retiring=False))
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.prompt_followups(), [{**RETIRE, "key": watch.prompt_key}])
        self.assertFalse(watch.prompt_path.exists())

    def test_a_prompt_that_never_alerted_sends_no_retire(self) -> None:
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        self.assertTrue(self.prompt_state().exists())
        self.panes["unit-one"].update(agent_status="idle", pane=PANE)
        self.assertEqual(self.tick(START + 30).returncode, 0)
        self.assertEqual(self.sent(), [])
        self.assertFalse(self.prompt_state().exists())

    def test_a_sent_prompt_alert_opens_one_rca_case_and_its_owner_is_reminded_once(self) -> None:
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        _ = transcript.write_text(tool_call("Bash", DELETE_CALL, START - 60))
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = OUTSIDE_PROMPT
        # A failed alert opens no case; the alert sent on the next tick opens one.
        _ = self.fail_file.write_text('["user"]')
        self.tell_prompt_owner(START)
        self.assertEqual(self.owner_messages(), [])
        _ = self.fail_file.write_text("[]")
        result = self.tick(START + 60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rca: opened 261006-1", result.stdout)
        case = cast(dict[str, object], json.loads((self.root / "state/message/rca/261006-1.json").read_text()))
        self.assertEqual((case["session"], case["production"], case["kind"], case["status"], case["commands"],
                          case["transcript"]),
                         ("unit-one", "showrunner", "prompt", "open", [DELETE_CALL["command"]], str(transcript)))
        # The case keeps when the wait began (the pending call's time), and the alert's sender and key,
        # which `rca.py fixed` retires it by.
        self.assertEqual((case["stopped"], case["alert_source"], case["alert_key"], case["waits"]),
                         (datetime.fromtimestamp(START - 60, ZoneInfo("UTC")).isoformat(), "stall-watch",
                          PROMPT_KEY, ""))
        owner = self.owner_messages()
        self.assertEqual([(item["to"], item["from"], item["key"]) for item in owner],
                         [(f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}", "rca", "rca-261006-1")])
        self.assertIn(DELETE_CALL["command"], owner[0]["text"])
        self.assertIn("rca.py start 261006-1 --owner", owner[0]["text"])
        # The same prompt opens nothing more; 30 minutes after the case opened its owner gets one reminder.
        _ = self.tick(START + 120)
        _ = self.tick(START + 60 + 1799)
        self.assertEqual(len(self.owner_messages()), 1)
        _ = self.tick(START + 60 + 1800)
        _ = self.tick(START + 60 + 1900)
        self.assertEqual([item["key"] for item in self.owner_messages()], ["rca-261006-1", "rca-261006-1-remind"])

    def test_a_pending_case_retries_without_resending_the_delivered_prompt_alert(self) -> None:
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        _ = transcript.write_text(tool_call("Bash", DELETE_CALL, START - 60))
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        with mock.patch.object(rca, "save", side_effect=OSError("case disk unavailable")):
            failed = self.tick(START)
        self.assertIn("rca: no case opened: OSError: case disk unavailable", failed.stderr)
        prompt = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
        self.assertTrue(prompt["alerted"])
        self.assertIn("case_pending", prompt)
        self.assertEqual(self.owner_messages(), [])
        result = self.tick(START + 120)
        self.assertIn("rca: opened 261006-1", result.stdout)
        prompt = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
        self.assertTrue(prompt["alerted"])
        self.assertNotIn("case_pending", prompt)
        case = self.root / "state/message/rca/261006-1.json"
        self.assertTrue(case.exists())
        saved = cast(dict[str, object], json.loads(case.read_text()))
        self.assertEqual(saved["commands"], [DELETE_CALL["command"]])
        self.assertEqual(saved["transcript"], str(transcript))
        _ = self.tick(START + 180)
        self.assertEqual([item["key"] for item in self.prompt_followups()], [PROMPT_KEY])
        self.assertEqual([item["key"] for item in self.owner_messages()], ["rca-261006-1"])
        self.assertEqual(len(self.prompt_notices()), 1)

    def test_a_cleared_prompt_retires_its_alert_and_keeps_retrying_its_pending_case(self) -> None:
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        with mock.patch.object(rca, "save", side_effect=OSError("case disk unavailable")):
            failed = self.tick(START + 60)
            self.assertIn("rca: no case opened: OSError: case disk unavailable", failed.stderr)
            prompt = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
            self.assertTrue(prompt["alerted"])
            self.assertIn("case_pending", prompt)
            self.assertEqual(self.owner_messages(), [])
            self.panes["unit-one"].update(agent_status="idle", pane=PANE)
            cleared = self.tick(START + 120)
        self.assertIn("rca: no case opened: OSError: case disk unavailable", cleared.stderr)
        self.assertEqual(self.prompt_followups()[1:], [RETIRE])
        self.assertFalse(self.prompt_state().exists())
        pending = list(self.state.glob("*.case.json"))
        self.assertEqual(len(pending), 1)
        prompt = cast(stall_watch.PromptWait, json.loads(pending[0].read_text()))
        self.assertTrue(prompt["retiring"])
        self.assertIn("case_pending", prompt)
        self.assertEqual(self.owner_messages(), [])
        result = self.tick(START + 180)
        self.assertIn("rca: opened 261006-1", result.stdout)
        self.assertTrue((self.root / "state/message/rca/261006-1.json").exists())
        self.assertFalse(self.prompt_state().exists())
        self.assertFalse(pending[0].exists())
        _ = self.tick(START + 240)
        self.assertEqual(self.prompt_followups()[1:], [RETIRE])
        self.assertEqual([item["key"] for item in self.owner_messages()], ["rca-261006-1"])
        self.assertEqual(len(self.prompt_notices()), 1)

    def test_a_retired_alerts_pending_case_does_not_delay_a_new_prompt_alert(self) -> None:
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        with mock.patch.object(rca, "save", side_effect=OSError("case disk unavailable")):
            failed = self.tick(START + 60)
            self.assertIn("rca: no case opened: OSError: case disk unavailable", failed.stderr)
            self.panes["unit-one"].update(agent_status="idle", pane=PANE)
            _ = self.tick(START + 120)
            self.assertEqual(self.prompt_followups()[1:], [RETIRE])
            self.assertFalse(self.prompt_state().exists())
            old_cases = list(self.state.glob("*.case.json"))
            self.assertEqual(len(old_cases), 1)
            transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
            _ = transcript.write_text(tool_call("Bash", DELETE_CALL, START + 180))
            self.panes["unit-one"]["agent_status"] = "blocked"
            self.panes["unit-one"]["pane"] = BASH_PROMPT
            _ = self.tick(START + 180)
            _ = self.tick(START + 180 + stall_watch.prompt_alert_seconds() - 1)
            self.assertEqual(self.prompt_followups()[1:], [RETIRE])
            self.tell_prompt_owner(START + 180 + stall_watch.prompt_alert_seconds())
            retry = self.tick(START + 180 + stall_watch.prompt_alert_seconds())
        self.assertIn("rca: no case opened: OSError: case disk unavailable", retry.stderr)
        self.assertEqual([item["key"] for item in self.prompt_followups()], [PROMPT_KEY, PROMPT_KEY, PROMPT_KEY])
        self.assertEqual(self.prompt_followups()[1], RETIRE)
        self.assertEqual(self.prompt_followups()[2]["text-id"], "stall_watch.permission_prompt")
        self.assertTrue(old_cases[0].exists())
        current = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
        self.assertTrue(current["alerted"])
        self.assertFalse(current["retiring"])
        self.assertIn("case_pending", current)
        self.assertEqual(self.owner_messages(), [])
        result = self.tick(START + 300)
        self.assertIn("rca: opened", result.stdout)
        self.assertFalse(old_cases[0].exists())
        self.assertEqual(list(self.state.glob("*.case.json")), [])
        current = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
        self.assertTrue(current["alerted"])
        self.assertNotIn("case_pending", current)
        _ = self.tick(START + 360)
        self.assertEqual([item["key"] for item in self.prompt_followups()], [PROMPT_KEY, PROMPT_KEY, PROMPT_KEY])
        self.assertEqual(len(self.owner_messages()), 2)
        self.assertEqual(len(self.prompt_notices()), 2)

    def test_a_helpers_pending_bash_call_names_its_command_cut_to_90_characters(self) -> None:
        from scripts.production import stall_watch
        from scripts.notify import push_texts
        helpers = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee" / "subagents"
        helpers.mkdir(parents=True)
        _ = (self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl").write_text(
            tool_call("Bash", {"command": "ls"}, START - 600) + tool_result())
        _ = (helpers / "agent-a1.jsonl").write_text(tool_call("Bash", {"command": "git status"}, START - 300, "toolu_a"))
        _ = (helpers / "agent-a2.jsonl").write_text(tool_call(
            "Bash", {"command": "cargo build -p cargo-handler", "description": "Build the handler crate"}, START - 60, "toolu_b"))
        with mock.patch.object(stall_watch, "PROJECTS_DIR", self.projects):
            pending = stall_watch.pending_tool("204f532d-a97a-59e7-a6a7-caf86af3f5ee")
        assert pending is not None
        self.assertEqual(pending.id, "toolu_b")
        # The command, never the description.
        self.assertEqual(stall_watch.prompt_request(BASH_PROMPT, pending), "run cargo build -p cargo-handler")
        long = stall_watch.PendingTool("x", "Bash", {"command": "echo " + "y" * 120}, START)
        self.assertEqual(stall_watch.prompt_request("", long), "run echo " + "y" * 84 + "…")
        for unit, title in (("handler", "handler is stuck at a permission prompt"),
                            ("cargo-handler", "cargo-handler stuck at a permission prompt"),
                            ("cargo-handler-worker", "cargo-handler-… stuck at a permission prompt")):
            with self.subTest(unit=unit):
                rendered = push_texts.render(stall_watch.PROMPT_TEXT_ID, unit=unit, machine="natedev",
                                             since="09:01 AST", request="run cargo build -p cargo-handler")
                self.assertEqual(rendered.title, title)
                self.assertLessEqual(len(rendered.title), 44)
                self.assertEqual(rendered.body, "It asks to run cargo build -p cargo-handler.")
                self.assertEqual(rendered.message, f"Session: {unit}\n"
                                 + f"Action: On natedev, open the {unit} herdr tab and answer its prompt\n"
                                 + "It asks to run cargo build -p cargo-handler.")

    def test_blocked_turn_end_waits_for_a_new_unblocked_status(self) -> None:
        self.configure({"showrunner": ["unit-one"]}, stall_minutes=10)
        for status in ("— blocked: waiting on the showrunner: G1 clears\n",
                       "— blocked: the 96-hour measurement window closes\n"):
            with self.subTest(status=status):
                self.panes["unit-one"]["pane"] = status
                self.assertEqual(self.tick(START).returncode, 0)
                self.assertEqual(self.tick(START + 600).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.panes["unit-one"]["pane"] = status + "— holding: ready for next task\n"
                self.assertEqual(self.tick(START + 601).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.tick(START + 1201).returncode, 0)
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()},
                                 {"bump", "tell"})
                self.send_log.unlink()
                for path in self.state.glob("*.json"):
                    path.unlink()

    def write_context_usage(self, tokens: int, *, window: int = 300_000) -> None:
        """Write the test config and the most recent usage record."""
        _ = write_config_fixture(self.root / "context_usage.conf", "transcript.tail_bytes=524288\n")
        registry = self.root / "models.conf"
        _ = write_registry(registry, {"claude.context": {"default": str(window)}}, replace_sections=("claude.context",))
        self.environment["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = "400k"
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        entries = [{"type": "assistant", "message": {"model": "claude-test-1", "usage": usage}}
                   for usage in ({"input_tokens": 400_000},
                                 {"input_tokens": tokens // 3, "cache_creation_input_tokens": tokens // 3,
                                  "cache_read_input_tokens": tokens - 2 * (tokens // 3),
                                  "output_tokens": 400_000})]
        _ = transcript.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
        os.utime(transcript, (START - 3600, START - 3600))

    def test_only_blocked_turns_bump_near_compaction_and_other_waits_reset_the_stretch(self) -> None:
        self.configure({"showrunner": ["unit-one"]}, stall_minutes=10)
        blocked = "— blocked: my context is full; it compacts on the next turn"
        window = 283_800
        trigger = context_usage.trigger_tokens(window)
        threshold = context_usage.handoff_threshold(window)
        self.assertEqual(trigger, 250_800)
        # Blocked turns wake at the threshold, the accounts reading, the trigger and above the trigger.
        for status, tokens in [(blocked, tokens) for tokens in (threshold, 245_621, trigger, trigger + 1)] + [
                (f"— {kind}: waiting", threshold) for kind in ("done", "gate", "decision")] + [
                ("— holding: until 18:00", threshold),
                ("— holding: your confirmed values until 18:00", threshold)]:
            with self.subTest(status=status, tokens=tokens):
                pane = f"● {status}\n"
                self.panes["unit-one"]["pane"] = pane
                self.write_context_usage(tokens, window=window)
                self.state.mkdir(exist_ok=True)
                path = self.watches["unit-one"].stretch_path
                stretch = stall_watch.Stretch(pane_hash=hashlib.sha256(pane.strip().encode()).hexdigest(), since=START - 601,
                    bump_sent=False, tell_sent=False, reported_status="")
                _ = path.write_text(json.dumps(stretch))
                self.assertEqual(self.tick(START).returncode, 0)
                wakes = status == blocked
                self.assertEqual(len(self.sent()), 2 if wakes else 0)
                self.assertEqual(self.tick(START + 600).returncode, 0)
                sent = self.sent()
                self.assertEqual(len(sent), 2 if wakes else 0)
                if not wakes:
                    self.assertEqual(sent, [])
                else:
                    tell, = [item for item in sent if item["key"].endswith(":tell")]
                    bump, = [item for item in sent if item["key"].endswith(":bump")]
                    self.assertEqual(bump["key"].rsplit(":", 1)[-1], "bump")
                    self.assertIn("204f532d-a97a-59e7-a6a7-caf86af3f5ee.sock", bump["to"])
                    self.assertEqual(tell["key"].rsplit(":", 1)[-1], "tell")
                    self.assertIn("54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock", tell["to"])
                    self.assertIn(f"Last status: {status}", tell["text"])
                saved = cast(stall_watch.Stretch, json.loads(path.read_text()))
                self.assertEqual(saved["since"], START - 601 if wakes else START + 600)
                self.assertEqual(saved["reported_status"], status if wakes else "")
                self.assertEqual(saved["bump_sent"], wakes)
                self.assertEqual(saved["tell_sent"], wakes)
                self.send_log.unlink(missing_ok=True)
                path.unlink()

    def test_pauses_and_external_owners_stay_quiet_even_at_the_compaction_wake(self) -> None:
        statuses = (
            "holding: paused until the showrunner says resume",
            "— holding: waiting on the showrunner",
            "● — holding: waiting for the user",
            "⏺ — holding: held on another unit",
            "— holding: waiting on another session",
            "— holding: waiting on session:peer-id",
            "— holding: waiting on typesafe",
            "— blocked: waiting on the showrunner",
        )
        self.configure({"showrunner": ["unit-one", "typesafe"]})
        # A peer may be absent from herdr; the production's live rows still name its owner.
        window = 300_000
        threshold = context_usage.handoff_threshold(window)
        for tokens in (threshold - 1, threshold):
            for status in statuses:
                with self.subTest(status=status, tokens=tokens):
                    self.panes["unit-one"]["pane"] = status + "\n"
                    self.write_context_usage(tokens, window=window)
                    for at in (START, START + 3600):
                        result = self.tick(at)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(self.sent(), [])
                        path, = self.state.glob("*.json")
                        stretch = cast(stall_watch.Stretch, json.loads(path.read_text()))
                        self.assertEqual(stretch["since"], at)
                        self.assertFalse(stretch["bump_sent"])
                        self.assertFalse(stretch["tell_sent"])

    def test_latest_transcript_wait_on_natedev_overrides_a_stale_pane(self) -> None:
        _ = showrunner_relationship("natedev")
        self.panes["unit-one"]["pane"] = "— holding: waiting on the second blind code reviewer\n"
        transcript = self.projects / "project/204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        waiting = "— holding: no job: waiting on natedev for the next assignment"
        _ = transcript.write_text(json.dumps(self.said({"type": "text", "text": waiting})) + "\n")
        os.utime(transcript, (START - 3600, START - 3600))
        for at in (START, START + 600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.sent(), [])
        # An actual new assignment still recovers if its own work stops.
        _ = transcript.write_text(json.dumps(self.said({"type": "tool_use", "name": "Bash"})) + "\n")
        os.utime(transcript, (START - 3600, START - 3600))
        self.panes["unit-one"]["pane"] = PANE
        self.assertEqual(self.tick(START + 601).returncode, 0)
        self.assertEqual(self.tick(START + 901).returncode, 0)
        tell, = [item for item in self.sent() if item["key"].endswith(":tell")]
        self.assertIn("Last status: none on screen", tell["text"])
        self.assertEqual(len(self.sent()), 2)

    def test_a_resumed_holding_unit_gets_a_fresh_idle_stretch_before_its_bump(self) -> None:
        cases = (
            ("holding: paused until the showrunner says resume\n", "", "waiting"),
            ("holding: waiting on the unit tests\nLogin reached its time limit\n",
             "unit-one: the Claude login reached its time limit and needs /login.", "login limit"),
            ("holding: waiting on the unit tests\nLogin reached its time limit\n", "", "fresh"),
            ("● Login reached its time limit · Please run /login\n"
             + "❯ You were moved from claude4 to claude2.\n● The gate is running.\n", "", "resumed"),
            ("holding: waiting on the unit tests\nLogin reached its time limit\n", "", "restarted"),
            (PANE, "", "missing transcript"),
        )
        for pane, notice, decision in cases:
            with self.subTest(decision=decision):
                self.send_log.unlink(missing_ok=True)
                self.watches["unit-one"].stretch_path.unlink(missing_ok=True)
                (self.root / "usage.json").unlink(missing_ok=True)
                self.panes["unit-one"]["pane"] = pane
                transcript = self.projects / "project" / f"{unit_session('unit-one')}.jsonl"
                _ = transcript.write_text("{}\n")
                os.utime(transcript, (START - 3600, START - 3600))
                record_path = self.sessions / f"{self.panes['unit-one']['pid']}.json"
                record = cast(dict[str, object], json.loads(record_path.read_text()))
                _ = record.pop("startedAt", None)
                error = stall_watch.TranscriptEntry(type="assistant", isApiErrorMessage=True,
                    timestamp=datetime.fromtimestamp(START - 60, ZoneInfo("UTC")).isoformat(),
                    message={"content": [{"type": "text", "text": "Login reached its time limit · Please run /login"}]})
                if decision != "waiting":
                    _ = transcript.write_text(json.dumps(error) + "\n")
                    os.utime(transcript, (START - 60, START - 60))
                if decision == "restarted":
                    record["startedAt"] = (START - 30) * 1000
                _ = record_path.write_text(json.dumps(record))
                if decision in ("fresh", "resumed", "restarted", "missing transcript"):
                    if decision == "resumed":
                        with transcript.open("a") as output:
                            _ = output.write(json.dumps({**self.said({"type": "text", "text": "The gate is running."}),
                                "timestamp": datetime.fromtimestamp(START - 2, ZoneInfo("UTC")).isoformat()}) + "\n")
                        os.utime(transcript, (START - 2, START - 2))
                    at = datetime.fromtimestamp(START - (1 if decision == "fresh" else 120), ZoneInfo("UTC")).isoformat()
                    _ = (self.root / "usage.json").write_text(json.dumps({
                        "_directory_logins": {usage_store.directory_key("Claude", str(self.root / ".claude")):
                                              "fixture@example.invalid"},
                        "fixture@example.invalid": {"read_outcome": UsageReadOutcome.OK,
                                                     "weekly": {"left": 50, "resets": "", "at": at}},
                    }))
                    if decision == "missing transcript":
                        transcript.unlink()
                        (self.root / "usage.json").unlink()
                    result = self.tick(START)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("inspected showrunner/unit-one: fresh", result.stdout)
                    self.assertEqual(self.sent(), [])
                    self.assertEqual(self.tick(START + 300).returncode, 0)
                    resumed = self.sent()
                    self.assertEqual(len(resumed), 2)
                    self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in resumed}, {"bump", "tell"})
                    tell = next(item for item in resumed if item["key"].endswith(":tell"))
                    self.assertIn("nothing running; bumped", tell["text"])
                    continue
                notices = [notice] if notice else []
                for at in (START, START + 60, START + 90, START + 120, START + 3600):
                    if notice:
                        self.panes["unit-one"]["pane"] = PANE if at == START + 60 else pane
                        if at == START + 90:
                            saved = self.watches["unit-one"].stretch_path.read_bytes()
                            with mock.patch.object(stall_watch, "lines_from_end", side_effect=OSError("fixture read failed")):
                                result = self.tick(at)
                            self.assertEqual(result.returncode, 0, result.stderr)
                            self.assertEqual(self.watches["unit-one"].stretch_path.read_bytes(), saved)
                            self.assertEqual([item["text"] for item in self.sent()], notices)
                            continue
                    result = self.tick(at)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(f"inspected showrunner/unit-one: {decision}", result.stdout)
                    self.assertEqual([item["text"] for item in self.sent()], notices)
                if notice:
                    tell, = self.sent()
                    self.assertTrue(tell["key"].endswith(":tell"))
                    self.assertEqual(tell["to"], f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}")
                    good_read = datetime.fromtimestamp(START + 3600, ZoneInfo("UTC")).isoformat()
                    for offset, outcome in ((0.1, UsageReadOutcome.OK), (0.2, UsageReadOutcome.RATE_LIMITED_429)):
                        with self.subTest(usage_outcome=outcome):
                            _ = (self.root / "usage.json").write_text(json.dumps({
                                "_directory_logins": {usage_store.directory_key("Claude", str(self.root / ".claude")):
                                                      "fixture@example.invalid"},
                                "fixture@example.invalid": {"read_outcome": outcome,
                                                             "weekly": {"left": 50, "resets": "", "at": good_read}},
                            }))
                            result = self.tick(START + 3600 + offset)
                            self.assertEqual(result.returncode, 0, result.stderr)
                            self.assertEqual([item["text"] for item in self.sent()], notices)
                            saved_stretch = cast(stall_watch.Stretch, json.loads(self.watches["unit-one"].stretch_path.read_text()))
                            self.assertNotIn("login_since", saved_stretch)
                self.panes["unit-one"]["pane"] = pane + "holding: waiting on the unit tests\n"
                if notice:
                    _ = transcript.write_text(json.dumps(self.said({"type": "text", "text": "I resumed the unit tests."})) + "\n")
                    os.utime(transcript, (START + 3601, START + 3601))
                self.assertEqual(self.tick(START + 3601).returncode, 0)
                self.assertEqual([item["text"] for item in self.sent()], notices)
                self.assertEqual(self.tick(START + 3901).returncode, 0)
                resumed = self.sent()[len(notices):]
                self.assertEqual(len(resumed), 2)
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in resumed}, {"bump", "tell"})
                if notice:
                    error["timestamp"] = datetime.fromtimestamp(START + 4200, ZoneInfo("UTC")).isoformat()
                    _ = transcript.write_text(json.dumps(error) + "\n")
                    self.panes["unit-one"]["pane"] = PANE
                    for at in (START + 4200, START + 7800):
                        self.assertEqual(self.tick(at).returncode, 0)
                        login_notices = [item for item in self.sent() if item["text"] == notice]
                        self.assertEqual(len(login_notices), 2)
                        self.assertNotEqual(login_notices[0]["key"], login_notices[1]["key"])

    def test_status_vocabulary_is_reread_without_restarting_the_watcher(self) -> None:
        self.panes["unit-one"]["pane"] = "holding: budget nap\n"
        self.assertEqual(self.tick(START).returncode, 0)
        _ = self.watch_settings(prompt_grace_seconds="0", paused_status_pattern=r"\bbudget nap\b")
        self.assertEqual(self.tick(START + 300).returncode, 0)
        self.assertEqual(self.sent(), [])
        _ = self.watch_settings(prompt_grace_seconds="0")
        self.assertEqual(self.tick(START + 301).returncode, 0)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.tick(START + 601).returncode, 0)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})

    def test_a_unit_with_a_pause_record_gets_no_bump_and_no_tell(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.current_session == unit_session("unit-one"))
        _ = staff.pause(str(row.id), "fixture pause")
        self.assertEqual(self.tick(START).returncode, 0)
        result = self.tick(START + 3600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("inspected showrunner/unit-one: paused", result.stdout)
        self.assertEqual(self.sent(), [])

    def test_a_paused_turn_end_in_the_transcript_also_prevents_bumps(self) -> None:
        self.compacted(self.said({"type": "text", "text": "holding: paused until the showrunner says resume"}))
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 3600).returncode, 0)
        self.assertEqual(self.sent(), [])

    def test_missing_watch_status_patterns_recover_from_committed_config(self) -> None:
        git_environment = fixture_git_environment(self.root)
        _ = subprocess.run(["git", "-C", str(self.root), "init", "-q"], env=git_environment, check=True,
                           capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        _ = commit_repository(self.root, "Save the watch configuration", "stall_watch.conf", env=git_environment)
        configuration = self.root / "stall_watch.conf"
        missing = ("paused_status_pattern=", "external_wait_pattern=", "external_owner_pattern=")
        _ = configuration.write_text("".join(
            line for line in configuration.read_text().splitlines(keepends=True) if not line.startswith(missing)))
        status = "holding: paused until the showrunner says resume"
        with mock.patch.dict(os.environ, self.environment):
            self.assertTrue(stall_watch.status_defers_bump(status, (), ()))
            self.assertFalse(stall_watch.status_defers_bump("holding: waiting on tests", (), ()))
        self.panes["unit-one"]["pane"] = status + "\n"
        for at in (START, START + 3600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("invalid status rule", result.stderr)
        self.assertEqual(self.sent(), [])

    def test_an_invalid_status_rule_reports_the_problem_without_bumping(self) -> None:
        self.panes["unit-one"]["pane"] = "holding: paused until the showrunner says resume\n"
        _ = self.watch_settings(prompt_grace_seconds="0", paused_status_pattern="[")
        for at in (START, START + 3600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("no bump: invalid status rule", result.stderr)
            self.assertEqual(self.sent(), [])

    def test_an_own_worker_wait_recovers_after_the_worker_stops_without_a_status_change(self) -> None:
        for status in ("holding: waiting on the Codex writer for ticket 49",
                       "holding: waiting on the Codex worker for ticket 49",
                       "holding: waiting on the reviewer",
                       "holding: waiting on the tests"):
            with self.subTest(status=status):
                self.panes["unit-one"]["pane"] = status + "\n"
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.send_log.unlink(missing_ok=True)
                # The recording ps fixture models the unit's worker launcher, then its termination.
                director_pid = self.unit_one_pid
                self.process_rows.append(f"{director_pid + 1} {director_pid} bash scripts/agents/agent_bg.sh running")
                for at in (START, START + 300):
                    result = self.tick(at)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.sent(), [])
                path, = self.state.glob("*.json")
                stretch = cast(stall_watch.Stretch, json.loads(path.read_text()))
                self.assertEqual(stretch["since"], START + 300)
                self.assertFalse(stretch["bump_sent"])
                self.assertFalse(stretch["tell_sent"])
                _ = self.process_rows.pop()
                self.assertEqual(self.tick(START + 301).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.tick(START + 601).returncode, 0)
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})
                self.assertEqual(len(self.sent()), 2)
                tell = next(item for item in self.sent() if item["key"].endswith(":tell"))
                self.assertIn(f"Last status: {status}", tell["text"])

    def test_malformed_owner_captures_preserve_other_units_and_pending_deliveries(self) -> None:
        self.configure({"showrunner": ["unit-one", "bad", "following"]})
        _ = self.unit("bad")
        _ = self.unit("following")
        for name in ("unit-one", "following"):
            self.panes[name]["pane"] = PANE
        self.panes["bad"]["pane"] = "holding: waiting on the showrunner\n"
        for pattern in (r"\bwaiting\b(?P<owner>never)?", r"\bwaiting\b(?P<owner>)", r"\bwaiting\b"):
            with self.subTest(pattern=pattern):
                _ = self.watch_settings(prompt_grace_seconds="0", external_wait_pattern=pattern)
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.send_log.unlink(missing_ok=True)
                for at in (START, START + 300):
                    result = self.tick(at)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("bad: no bump: invalid status rule", result.stderr)
                    self.assertIn("external_wait_pattern must capture a nonempty owner", result.stderr)
                sent = self.sent()
                self.assertEqual(len(sent), 4)
                self.assertEqual({item["to"] for item in sent if item["key"].endswith(":bump")},
                                 {f"uds:{self.root / (unit_session(name) + '.sock')}"
                                  for name in ("unit-one", "following")})
                self.assertEqual(len([item for item in sent if item["key"].endswith(":tell")]), 2)

    def test_a_waiting_unit_below_compaction_stays_quiet_and_resets_its_stretch(self) -> None:
        self.configure({"showrunner": ["unit-one"]}, stall_minutes=10)
        pane = "● — blocked: my context is full; it compacts on the next turn\n"
        self.panes["unit-one"]["pane"] = pane
        window = 300_000
        self.write_context_usage(context_usage.handoff_threshold(window) - 1, window=window)
        self.environment["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = "250000"
        self.write_panes()
        cmdline = Path(self.environment["HERDR_PROC"]) / str(self.unit_one_pid) / "cmdline"
        _ = cmdline.write_bytes(b"claude\0--autocompact\x00300000\0")
        self.state.mkdir(exist_ok=True)
        path = self.watches["unit-one"].stretch_path
        stretch = stall_watch.Stretch(pane_hash=hashlib.sha256(pane.strip().encode()).hexdigest(), since=START - 601,
                                      bump_sent=False, tell_sent=False, reported_status="")
        _ = path.write_text(json.dumps(stretch))
        for at in (START, START + 600):
            self.assertEqual(self.tick(at).returncode, 0)
            self.assertEqual(self.sent(), [])
            path, = self.state.glob("*.json")
            stretch = cast(stall_watch.Stretch, json.loads(path.read_text()))
            self.assertEqual(stretch["since"], at)
            self.assertFalse(stretch["bump_sent"])
            self.assertFalse(stretch["tell_sent"])
            self.assertEqual(stretch["reported_status"], "")

    def test_a_compacted_waiting_unit_does_not_wake_from_its_discarded_usage(self) -> None:
        self.panes["unit-one"]["pane"] = "— blocked: my context is full; it compacts on the next turn\n"
        self.write_context_usage(context_usage.trigger_tokens(300_000))
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        with transcript.open("a") as file:
            _ = file.write(json.dumps({"type": "system", "compactMetadata": {"postTokens": 1000}}) + "\n")
        os.utime(transcript, (START - 3600, START - 3600))
        for at in (START, START + 600):
            self.assertEqual(self.tick(at).returncode, 0)
            self.assertEqual(self.sent(), [])
            path, = self.state.glob("*.json")
            stretch = cast(stall_watch.Stretch, json.loads(path.read_text()))
            self.assertEqual(stretch["since"], at)

    def test_one_line_blocked_reply_supersedes_older_holding_with_either_bullet(self) -> None:
        for bullet in ("●", "⏺"):
            with self.subTest(bullet=bullet):
                self.panes["unit-one"]["pane"] = (
                    "  — holding: waiting on the Codex writer for ticket 49\n"
                    + f"{bullet} — blocked: waiting on the showrunner: sync\n")
                for at in (START, START + 300, START + 600):
                    self.assertEqual(self.tick(at).returncode, 0)
                    self.assertEqual(self.sent(), [])
                    path, = self.state.glob("*.json")
                    stretch = cast(stall_watch.Stretch, json.loads(path.read_text()))
                    self.assertEqual(stretch["since"], at)
                    self.assertFalse(stretch["bump_sent"])
                    self.assertFalse(stretch["tell_sent"])
                    self.assertEqual(stretch["reported_status"], "")

    def test_a_queued_or_repeat_held_idle_notice_is_sent_once(self) -> None:
        replies = (("QUEUED: unit-one: deadline passed while waiting for the conversation lock, so it is kept for it", 1),
                   ("HELD: repeat guard: copy 2 held; owner notice queued", 4))
        for reply, status in replies:
            with self.subTest(reply=reply):
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.send_log.unlink(missing_ok=True)
                self.environment["STALL_TEST_NOTICE_SEND_REPLY"] = reply
                self.environment["STALL_TEST_NOTICE_SEND_STATUS"] = str(status)
                self.panes["unit-one"]["pane"] = "  — holding: waiting on the Codex writer for ticket 49\n"
                for at in (START, START + 300, START + 600, START + 900):
                    self.assertEqual(self.tick(at).returncode, 0)
                sent = self.sent()
                self.assertEqual(sorted(item["key"].rsplit(":", 1)[-1] for item in sent), ["bump", "tell"])
                path, = self.state.glob("*.json")
                stretch = stall_watch.saved_stretch(path)
                self.assertTrue(stretch["bump_sent"])
                self.assertTrue(stretch["tell_sent"])

    def test_one_line_own_holding_reply_resets_reported_stretch_and_bumps_without_bullet(self) -> None:
        old = "— holding: waiting on the Codex writer for ticket 49"
        self.panes["unit-one"]["pane"] = f"  {old}\n"
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 300).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        path, = self.state.glob("*.json")
        stretch = cast(stall_watch.Stretch, json.loads(path.read_text()))
        self.assertEqual(stretch["reported_status"], old)
        status = "— holding: ready for next task"
        self.panes["unit-one"]["pane"] += f"● {status}\n"
        self.assertEqual(self.tick(START + 301).returncode, 0)
        stretch = cast(stall_watch.Stretch, json.loads(path.read_text()))
        self.assertEqual(stretch["since"], START + 301)
        self.assertFalse(stretch["bump_sent"])
        self.assertFalse(stretch["tell_sent"])
        self.assertEqual(stretch["reported_status"], "")
        self.assertEqual(self.tick(START + 600).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual(self.tick(START + 601).returncode, 0)
        self.assertEqual(len(self.sent()), 4)
        tell = next(item for item in self.sent()[2:] if item["key"].endswith(":tell"))
        self.assertTrue(tell["text"].endswith(f"Last status: {status}"))
        self.assertNotIn("●", tell["text"])
        stretch = cast(stall_watch.Stretch, json.loads(path.read_text()))
        self.assertEqual(stretch["reported_status"], status)

    def test_turn_end_words_inside_sentences_do_not_match(self) -> None:
        for line in ("● I was holding: on the user", "※ recap: the unit said — holding: on the user"):
            with self.subTest(line=line):
                self.assertIsNone(stall_watch.TURN_END.search(line))

    def test_gate_turn_end_waits_until_a_later_holding_status_stalls(self) -> None:
        self.configure({"showrunner": ["unit-one"]}, stall_minutes=10)
        for status in ("— gate: the user runs the Mac Claude go-live and controls at a Mac terminal\n",
                       "gate: the user runs the Mac Claude go-live and controls at a Mac terminal\n"):
            with self.subTest(status=status):
                self.panes["unit-one"]["pane"] = status
                self.assertEqual(self.tick(START).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.tick(START + 600).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.panes["unit-one"]["pane"] = status + "— holding: ready for next task\n"
                self.assertEqual(self.tick(START + 601).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.tick(START + 1200).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.tick(START + 1201).returncode, 0)
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()},
                                 {"bump", "tell"})
                self.send_log.unlink(missing_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()

    def test_decision_turn_end_waits_until_a_later_holding_status_stalls(self) -> None:
        self.configure({"showrunner": ["unit-one"]}, stall_minutes=10)
        for status in ("— decision: the user chooses whether to proceed\n",
                       "decision: the user chooses whether to proceed\n"):
            with self.subTest(status=status):
                self.panes["unit-one"]["pane"] = status
                self.assertEqual(self.tick(START).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.tick(START + 600).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.panes["unit-one"]["pane"] = status + "— holding: ready for next task\n"
                self.assertEqual(self.tick(START + 601).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.tick(START + 1200).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.tick(START + 1201).returncode, 0)
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()},
                                 {"bump", "tell"})
                self.send_log.unlink(missing_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()

    def compacted(self, *entries: dict[str, object]) -> None:
        """The pane after an idle compaction, and a transcript whose last turn holds `entries`."""
        self.panes["unit-one"]["pane"] = "✻ Conversation compacted (ctrl+o for history)\n"
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        after = [{"type": "system", "subtype": "compact_boundary"},
                 {"type": "user", "message": {"content": "summary: the unit was holding: on the user"}},
                 {"type": "attachment"}]
        _ = transcript.write_text("".join(json.dumps(entry) + "\n" for entry in (*entries, *after)))
        os.utime(transcript, (START - 3600, START - 3600))

    @staticmethod
    def said(*blocks: dict[str, str]) -> dict[str, object]:
        return {"type": "assistant", "message": {"content": list(blocks)}}

    def test_a_compacted_pane_reads_a_blocked_turn_end_from_the_transcript(self) -> None:
        peer_prompt: dict[str, object] = {
            "type": "user", "message": {"content": "Peer update: the Ghostty check remains blocked."}}
        peer_result: dict[str, object] = {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "peer-call", "content": "Peer update sent."}]}}
        for peer_entries in ([],
                             [peer_prompt, self.said({"type": "text", "text": "—"})],
                             [peer_prompt,
                              self.said({"type": "tool_use", "name": "Bash", "id": "peer-call"}),
                              peer_result,
                              self.said({"type": "text", "text": " \n—\n "})]):
            with self.subTest(peer_entries=peer_entries):
                self.send_log.unlink(missing_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.compacted(self.said({"type": "text", "text": "Ready for the check."}),
                               self.said({"type": "thinking", "thinking": ""}),
                               self.said({"type": "text", "text": "Waiting.\n\n— blocked: the user's Ghostty check"}),
                               *peer_entries)
                if peer_entries:
                    self.panes["unit-one"]["pane"] = "— holding: waiting on the tests\n"
                self.assertEqual(self.tick(START).returncode, 0)
                self.assertEqual(self.tick(START + 3600).returncode, 0)
                self.assertEqual(self.sent(), [])

    def test_a_compacted_pane_bumps_when_the_transcript_names_own_work_or_went_on(self) -> None:
        peer_prompt: dict[str, object] = {"type": "user", "message": {"content": [
            {"type": "text", "text": "Peer update: the Ghostty check remains blocked."}]}}
        for last, status in (([self.said({"type": "text", "text": "— holding: waiting on the tests"})],
                              "— holding: waiting on the tests"),
                             ([self.said({"type": "text", "text": "— blocked: the user's Ghostty check"}),
                               self.said({"type": "tool_use", "name": "Bash"})], "none on screen"),
                             ([self.said({"type": "text", "text": "— blocked: the user's Ghostty check"}),
                               self.said({"type": "text", "text": "I continue the tests."}),
                               self.said({"type": "text", "text": "—"})], "none on screen"),
                             ([self.said({"type": "text", "text": "— blocked: the user's Ghostty check"}),
                               self.said({"type": "text", "text": "—"}),
                               self.said({"type": "tool_use", "name": "Bash"})], "none on screen"),
                             ([self.said({"type": "text", "text": "— blocked: the user's Ghostty check"}),
                               self.said({"type": "tool_use", "name": "Bash"}),
                               peer_prompt,
                               self.said({"type": "text", "text": "—"})], "none on screen")):
            with self.subTest(status=status):
                self.compacted(*last)
                self.assertEqual(self.tick(START).returncode, 0)
                self.assertEqual(self.tick(START + 300).returncode, 0)
                tell = next(item for item in self.sent() if item["key"].endswith(":tell"))
                self.assertIn(f"Last status: {status}", tell["text"])
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()},
                                 {"bump", "tell"})
                self.send_log.unlink()
                for path in self.state.glob("*.json"):
                    path.unlink()

    def test_holding_statuses_log_each_pass_without_any_delivery(self) -> None:
        _ = (self.root / "build_targets.conf").write_text(
            "targets=natedev,mac\npinned_targets=hana-gpu\nkind.natedev=local\nplatform.natedev=linux\n"
            + "kind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n" + UNREACHABLE_WAIT_FIXTURE)
        (self.root / "mac_test.conf").touch()
        mac_state = self.root / "mac-state"
        self.environment["MAC_TEST_STATE_DIR"] = str(mac_state)
        cases = (
            ("— holding: no work until the showrunner restarts it on your word", "", True),
            ("holding: waiting on your confirmed values", "", True),
            ("— holding: waiting for the fps hold release", "natedev", True),
            ("holding: the build hold ended; waiting for my tests", "natedev", False),
            ("holding: waiting for the build hold log", "natedev", False),
            ("— holding: waiting on the natedev hold release", "mac", False),
            ("— holding: waiting on the hana-gpu hold release", "mac", False),
        )
        for status, held_target, holding in cases:
            with self.subTest(status=status):
                holders = Path(self.environment["BUILD_HOLD_DIR"])
                holder = holders / "fps"
                for path in (holder, mac_state / "block.json", self.send_log):
                    path.unlink(missing_ok=True)
                if held_target == "natedev":
                    holders.mkdir(exist_ok=True)
                    _ = write_holder(holders, "fps", "2026-10-06T18:59:00+00:00", "Build tests")
                if held_target == "mac":
                    with mock.patch.dict(os.environ, {"MAC_TEST_STATE_DIR": str(mac_state)}):
                        write_mac_block(datetime.fromisoformat("2026-10-06T18:59:00+00:00"))
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.panes["unit-one"]["pane"] = status + "\n"
                for at in (START, START + 300, START + 600):
                    result = self.tick(at)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    if holding and at >= START + 300:
                        self.assertIn("inspected showrunner/unit-one: holding", result.stdout)
                        self.assertEqual(self.sent(), [])
                        path = self.watches["unit-one"].stretch_path
                        self.assertFalse(stall_watch.saved_stretch(path)["tell_sent"])
                        self.assertFalse(stall_watch.saved_stretch(path)["bump_sent"])
                if held_target == "natedev" and holding:
                    holder.unlink()
                    result = self.tick(START + 601)
                    self.assertEqual(result.returncode, 0, result.stderr)
                if held_target:
                    sent = self.sent()
                    self.assertEqual(len(sent), 2)
                    self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in sent}, {"bump", "tell"})

    def test_own_work_order_and_own_names_do_not_hold_the_unit(self) -> None:
        self.configure({"showrunner": ["unit-one"], "sdlc": ["style"]})
        for status in ("— holding: … until the Codex worker work order goes out",
                       "holding: waiting on unit-one",
                       "holding: waiting on label-of-unit-one",
                       "holding: waiting on different-remote-name",
                       "— holding: waiting on the style review"):
            with self.subTest(status=status):
                self.send_log.unlink(missing_ok=True)
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.panes["unit-one"]["pane"] = status + "\n"
                for at in (START, START + 300, START + 600):
                    result = self.tick(at)
                    self.assertEqual(result.returncode, 0, result.stderr)
                sent = self.sent()
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in sent}, {"bump", "tell"})
                self.assertEqual(len(sent), 2)
                tell, = [item for item in sent if item["key"].endswith(":tell")]
                self.assertEqual(tell["text"],
                                 f"unit-one idle since 12:00 PDT, nothing running; bumped. Last status: {status}")

    def test_holding_names_a_peer_or_showrunner_anywhere_in_the_line(self) -> None:
        self.configure({"showrunner": ["unit-one", "typesafe"]})
        _ = showrunner_relationship("sdlc")
        row = unit_membership("showrunner", "unit-one")
        peer_row = unit_membership("showrunner", "typesafe")
        cases = (
            ("showrunner", "holding: typesafe must provide the next result", "holding"),
            ("showrunner", "holding: showrunner must provide the next result", "holding"),
            ("natedev", "— holding: waiting on sdlc's message that the result is ready", "waiting"),
        )
        for production, status, decision in cases:
            with self.subTest(production=production, status=status):
                owner = showrunner_relationship(production)
                _ = staff.move(row.id, staff.ReportsTo(owner.id))
                _ = staff.move(peer_row.id, staff.ReportsTo(owner.id))
                self.configure({production: ["unit-one", "typesafe"]})
                _ = self.record_session(os.getpid(), owner.current_session, production)
                self.send_log.unlink(missing_ok=True)
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.panes["unit-one"]["pane"] = status + "\n"
                for at in (START, START + 300, START + 600):
                    result = self.tick(at)
                    self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.sent(), [])
                self.assertIn(f"inspected {production}/unit-one: {decision}", result.stdout)

    def test_own_shown_label_in_a_shared_session_does_not_hold_the_unit(self) -> None:
        self.panes["unit-one"].update(session="agents", label="build-unit",
                                      pane="holding: build-unit must dispatch its order\n")
        for at in (START, START + 300, START + 600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})
        self.assertEqual(len(self.sent()), 2)
        calls = fake_unit_host.calls(self.environment)
        self.assertEqual(calls.count(["--session", "agents", "pane", "list"]), 3)

    def test_failed_label_read_keeps_the_permission_prompt_path(self) -> None:
        self.panes["unit-one"].update(session="agents", label="build-unit", agent_status="blocked", pane=EDIT_PROMPT)
        with mock.patch.object(pane_reader.HerdrReader, "panes", side_effect=HerdrFailure("fixture labels unavailable")):
            for at in (START, START + 60, START + 120):
                result = self.tick(at)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr.count("stall-watch: agents: pane labels unavailable"), 1, result.stderr)
        self.assertEqual(len(self.prompt_notices()), 1)
        alert, = self.prompt_followups()
        self.assertEqual(alert["text-id"], "stall_watch.permission_prompt")
        self.assertEqual(alert["to"], "user")
        self.assertTrue(self.prompt_state().exists())
        self.assertFalse(any(item["key"].endswith(":bump") for item in self.sent()))

    def test_a_multiword_own_label_does_not_hold_the_unit(self) -> None:
        self.panes["unit-one"].update(session="agents", label="build-unit director",
                                      pane="holding: build-unit director must dispatch its order\n")
        for at in (START, START + 300, START + 600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})
        self.assertEqual(len(self.sent()), 2)

    def test_peer_occurrences_count_only_outside_complete_own_names(self) -> None:
        cases = (
            ("build-unit", "build-unit director", "build-unit director", True, True),
            ("build-unit director", "build-unit", "build-unit director", False, False),
            ("build-unit director", "build-unit", "build-unit director needs results from build-unit", True, False),
        )
        for own, peer, text, outside, deferred in cases:
            with self.subTest(own=own, peer=peer, text=text), mock.patch.dict(os.environ, self.environment):
                self.assertEqual(stall_watch.holding_names_outside(f"holding: {text}", (peer,), (own,)), outside)
                self.assertEqual(stall_watch.status_defers_bump(f"holding: waiting on {text}", (peer,), (own,)),
                                 deferred)

    def test_session_addresses_hold_only_when_they_name_another_session(self) -> None:
        for address in ("session:peer-id", f"session:{unit_session('unit-one')}"):
            for suffix in ("", "."):
                with self.subTest(address=address, suffix=suffix):
                    with mock.patch.dict(os.environ, self.environment):
                        self.assertEqual(stall_watch.status_defers_bump(
                            f"holding: waiting on {address}{suffix}", (), (f"session:{unit_session('unit-one')}",)),
                            address == "session:peer-id")
                    self.send_log.unlink(missing_ok=True)
                    self.state.mkdir(exist_ok=True)
                    for path in self.state.glob("*.json"):
                        path.unlink()
                    status = f"holding: results must arrive from {address}{suffix}"
                    self.panes["unit-one"]["pane"] = status + "\n"
                    for at in (START, START + 300, START + 600):
                        result = self.tick(at)
                        self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()},
                                     set() if address == "session:peer-id" else {"bump", "tell"})
                    if address != "session:peer-id":
                        tell, = [item for item in self.sent() if item["key"].endswith(":tell")]
                        self.assertIn("nothing running; bumped", tell["text"])

    def test_waiting_on_user_interface_tests_does_not_defer_a_bump(self) -> None:
        self.panes["unit-one"]["pane"] = "holding: waiting on user-interface tests\n"
        for at in (START, START + 300, START + 600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})
        self.assertEqual(len(self.sent()), 2)

    def test_hyphenated_own_work_words_do_not_name_an_outside_party(self) -> None:
        self.panes["unit-one"]["pane"] = "holding: my user-interface tests and your-own tests must finish\n"
        for at in (START, START + 300, START + 600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})
        self.assertEqual(len(self.sent()), 2)

    def test_a_sentence_period_ends_a_peer_name_but_a_version_suffix_does_not(self) -> None:
        self.configure({"showrunner": ["unit-one", "typesafe"]})
        for suffix in (".", ".v2"):
            with self.subTest(suffix=suffix):
                self.send_log.unlink(missing_ok=True)
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.panes["unit-one"]["pane"] = f"holding: results must arrive from typesafe{suffix}\n"
                for at in (START, START + 300, START + 600):
                    result = self.tick(at)
                    self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()},
                                 set() if suffix == "." else {"bump", "tell"})
                if suffix != ".":
                    tell, = [item for item in self.sent() if item["key"].endswith(":tell")]
                    self.assertIn("nothing running; bumped", tell["text"])

    def test_a_sentence_period_ends_the_units_own_shown_label(self) -> None:
        self.panes["unit-one"].update(session="agents", label="metrics", pane="holding: metrics.\n")
        for at in (START, START + 300, START + 600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})
        self.assertEqual(len(self.sent()), 2)

    def test_a_wait_on_own_name_with_extra_spaces_bumps_without_a_status_error(self) -> None:
        self.panes["unit-one"]["pane"] = "holding: waiting on  unit-one\n"
        for at in (START, START + 300, START + 600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("invalid status rule", result.stderr)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})
        self.assertEqual(len(self.sent()), 2)

    def test_holding_party_vocabulary_is_read_at_use(self) -> None:
        self.panes["unit-one"]["pane"] = "holding: the executive must approve the result\n"
        self.assertEqual(self.tick(START).returncode, 0)
        _ = self.watch_settings(prompt_grace_seconds="0", holding_party_pattern=r"\bexecutive\b")
        self.assertEqual(self.tick(START + 300).returncode, 0)
        self.assertEqual(self.sent(), [])
        _ = self.watch_settings(prompt_grace_seconds="0")
        self.assertEqual(self.tick(START + 301).returncode, 0)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})

    def test_holding_then_idle_in_the_same_stretch_keeps_the_bump_and_tell(self) -> None:
        self.panes["unit-one"]["pane"] = "holding: the executive must approve the result\n"
        _ = self.watch_settings(prompt_grace_seconds="0", holding_party_pattern=r"\bexecutive\b")
        for at in (START, START + 300, START + 600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
        path = self.watches["unit-one"].stretch_path
        held = stall_watch.saved_stretch(path)
        self.assertEqual(self.sent(), [])
        self.assertFalse(held["tell_sent"])
        self.assertFalse(held["bump_sent"])
        _ = self.watch_settings(prompt_grace_seconds="0")
        result = self.tick(START + 601)
        self.assertEqual(result.returncode, 0, result.stderr)
        sent = self.sent()
        self.assertEqual(len(sent), 2)
        bump, = [item for item in sent if item["key"].endswith(":bump")]
        tell, = [item for item in sent if item["key"].endswith(":tell")]
        self.assertIn("204f532d-a97a-59e7-a6a7-caf86af3f5ee.sock", bump["to"])
        self.assertIn("54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock", tell["to"])
        self.assertIn("idle since 12:00 PDT, nothing running; bumped", tell["text"])
        idle = stall_watch.saved_stretch(path)
        self.assertEqual(idle["since"], held["since"])
        self.assertTrue(idle["tell_sent"])
        self.assertTrue(idle["bump_sent"])
        self.assertEqual(self.tick(START + 602).returncode, 0)
        self.assertEqual(self.sent(), sent)

    def test_holding_turn_end_without_outside_party_bumps_idle_unit(self) -> None:
        self.configure({"showrunner": ["unit-one"]}, stall_minutes=10)
        self.panes["unit-one"]["pane"] = "— holding: waiting on a decision\n"
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 600).returncode, 0)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()},
                         {"bump", "tell"})

    def test_a_hold_that_states_its_end_is_not_reported_before_then(self) -> None:
        """START is 12:00 PDT: a hold ending at 14:00, dated or not, is reported only once 14:00 is past."""
        for status in ("— holding: waiting on the re-measure window, which ends 2026-10-06 14:00 PDT",
                       "— holding: waiting on the re-measure window until 14:00 PDT",
                       "— holding: waiting on the window until 21:00 UTC",
                       "— holding: waiting on the window, which opens Tue 10-06 14:00 PDT"):
            with self.subTest(status=status):
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.send_log.unlink(missing_ok=True)
                self.panes["unit-one"]["pane"] = status + "\n"
                for at in (START, START + 300, START + 7199):
                    self.assertEqual(self.tick(at).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.tick(START + 7199 + 300).returncode, 0)
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})

    def test_a_hold_naming_a_past_time_and_no_outside_party_bumps(self) -> None:
        """A time without a date is the nearest one: 11:50 read at 12:00 is this morning, not tonight."""
        for status in ("— holding: waiting on the tests since 11:50 PDT",
                       "— holding: waiting on the window, which ended 2026-10-06 11:00 PDT",
                       "— holding: waiting on the window, which closed Mon 10-05 14:00 PDT"):
            with self.subTest(status=status):
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.send_log.unlink(missing_ok=True)
                self.panes["unit-one"]["pane"] = status + "\n"
                self.assertEqual(self.tick(START).returncode, 0)
                self.assertEqual(self.tick(START + 300).returncode, 0)
                self.assertEqual(len(self.sent()), 2)
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})
                self.assertIn("nothing running; bumped", next(item["text"] for item in self.sent() if item["key"].endswith(":tell")))

    def test_shell_seen_then_gone_starts_a_new_idle_stretch(self) -> None:
        _ = self.tick(START)
        _ = self.tick(START + 300)
        self.assertEqual(len(self.sent()), 2)
        worker = subprocess.Popen(["sleep", str(TEST_HANG_GUARD_SECS)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.children.append(worker)
        self.process_rows.append(f"{worker.pid} {self.unit_one_pid} bash running")
        _ = self.tick(START + 360)
        _ = self.process_rows.pop()
        _ = self.tick(START + 361)
        self.assertEqual(len(self.sent()), 2)
        _ = self.tick(START + 661)
        self.assertEqual(len(self.sent()), 4)

    def test_done_turn_end_is_never_stalled(self) -> None:
        self.panes["unit-one"]["pane"] = "— done: phase finished\n"
        _ = self.tick(START)
        _ = self.tick(START + 3600)
        self.assertEqual(self.sent(), [])

    def test_done_turn_ends_reported_stretch_before_same_holding_status_returns(self) -> None:
        self.panes["unit-one"]["pane"] = "— holding: waiting on the tests\n"
        _ = self.tick(START)
        _ = self.tick(START + 300)
        first_keys = {item["key"] for item in self.sent()}
        self.panes["unit-one"]["pane"] = "— done: phase finished\n"
        _ = self.tick(START + 360)
        self.panes["unit-one"]["pane"] = "— holding: waiting on the tests\n"
        _ = self.tick(START + 361)
        _ = self.tick(START + 661)
        second = self.sent()[2:]
        self.assertEqual(len(second), 2)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in second}, {"bump", "tell"})
        self.assertTrue(first_keys.isdisjoint({item["key"] for item in second}))

    def test_failed_showrunner_delivery_retries_without_rebumping_unit(self) -> None:
        _ = self.fail_file.write_text(json.dumps([f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}"]))
        _ = self.tick(START)
        _ = self.tick(START + 300)
        first = self.sent()
        self.assertEqual(len(first), 2)
        _ = self.tick(START + 360)
        retry = self.sent()[2:]
        self.assertEqual(len(retry), 1)
        self.assertTrue(retry[0]["key"].endswith(":tell"))
        self.assertEqual(retry[0]["key"], next(item["key"] for item in first if item["key"].endswith(":tell")))
        _ = self.fail_file.write_text("[]")
        _ = self.tick(START + 420)
        _ = self.tick(START + 480)
        self.assertEqual(len(self.sent()), 4)

    def test_running_shell_or_worker_launcher_prevents_a_bump(self) -> None:
        director = next(row for row in staff.find(kind="unit")
                        if row.current_session == unit_session("unit-one"))
        supervisors: dict[int, list[str] | detached_run_process.ProcessArgumentsUnavailable] = {}

        def process_args(pid: int) -> list[str] | detached_run_process.ProcessArgumentsUnavailable | detached_run_process.ProcessAbsent:
            return supervisors.get(pid, detached_run_process.ProcessAbsent())

        cases = (
            ("director run by name", "", herdr.AgentStatus.IDLE, "director name", False, "running"),
            ("director run by ID", "", herdr.AgentStatus.IDLE, "director ID", False, "running"),
            ("director name with another ID", "", herdr.AgentStatus.IDLE, "director other ID", False, "running"),
            ("director run through a symlink", "", herdr.AgentStatus.IDLE, "director symlink", False, "running"),
            ("unreadable supervisor arguments", "", herdr.AgentStatus.IDLE, "director unreadable", False, "running"),
            ("shell", "bash", herdr.AgentStatus.IDLE, "", False, "running"),
            ("launcher", "bash scripts/agents/agent_bg.sh", herdr.AgentStatus.IDLE, "", False, "running"),
            ("busy pane", "", herdr.AgentStatus.WORKING, "", False, "running"),
            ("idle pane", "", herdr.AgentStatus.IDLE, "", False, "idle bump requested"),
            ("live detached run", "", herdr.AgentStatus.IDLE, "running", False, "running"),
            ("finished detached run", "", herdr.AgentStatus.IDLE, "finished", False, "idle bump requested"),
            ("malformed record beside a live run", "", herdr.AgentStatus.IDLE, "malformed", False, "idle bump requested"),
            ("live detached run outside the run roots", "", herdr.AgentStatus.IDLE, "running", True, "running"),
        )
        for pid, (label, command, status, detached_status, outside_roots, decision) in enumerate(cases, start=900001):
            with (self.subTest(case=label), ExitStack() as cleanup,
                  mock.patch.object(detached_run_process, "process_args", side_effect=process_args)):
                supervisors.clear()
                director_run = detached_status.startswith("director ")
                pane_worker = None if director_run else fixture_member("worker", name="test", parent=director.id)
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.send_log.unlink(missing_ok=True)
                with mock.patch.object(worker_panes, "observe_parents", return_value={}):
                    initial = self.tick(START)
                self.assertEqual(initial.returncode, 0, initial.stderr)
                self.assertIn("inspected showrunner/unit-one: fresh", initial.stdout)
                held_folder = self.root / "held" / "unit-one"
                if detached_status == "director symlink":
                    real_folder = held_folder.rename(self.root / "held-real")
                    _ = cleanup.callback(real_folder.rename, held_folder)
                    held_folder.symlink_to(real_folder, target_is_directory=True)
                    _ = cleanup.callback(held_folder.unlink)
                if outside_roots:
                    outside_folder = self.root / "outside" / "unit-one"
                    outside_folder.parent.mkdir()
                    _ = held_folder.rename(outside_folder)
                    held_folder = outside_folder
                    self.unheld_runs.add("unit-one")
                    _ = staff.set_run(director.id, staff.OpenRun(held_folder))
                detached_folder = held_folder / "detached_runs"
                malformed = detached_folder / "zz-malformed.json"
                if detached_status:
                    detached_folder.mkdir(parents=True, exist_ok=True)
                    owner = pane_worker or director
                    run_id = "worker-test"
                    owner_id = staff.StaffId("") if detached_status == "director name" else owner.id
                    if detached_status == "director other ID":
                        owner_id = staff.StaffId(fixture_runtime_id("other detached owner"))
                        run_id = f"{run_id}@{owner_id}"
                    record: detached_run_record.RunRecord = {
                        "run_id": run_id, "status": "finished" if detached_status == "finished" else "running",
                        "session_dir": str(detached_folder.parent),
                        "worker": "old-director-name" if detached_status == "director ID" else owner.name,
                        "staff_id": owner_id,
                        "label": "worker tests", "command": ["test"],
                        "log": str(detached_folder / f"{run_id}.log"), "started_at": START,
                        "pid": pid, "director_dir": str(self.root), "done_message_file": "",
                    }
                    path = detached_folder / f"{run_id}.json"
                    _ = path.write_text(json.dumps(record))
                    if record["status"] == "running":
                        supervisors[pid] = (detached_run_process.ProcessArgumentsUnavailable()
                                            if detached_status == "director unreadable"
                                            else ["detached_runs.py", "supervise", str(path.resolve())])
                    if detached_status == "malformed":
                        _ = malformed.write_text("{")
                if command:
                    worker = subprocess.Popen(["sleep", str(TEST_HANG_GUARD_SECS)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    self.children.append(worker)
                    claude_pid = self.unit_one_pid
                    self.process_rows.append(f"{worker.pid} {claude_pid} {command} running")
                observed: dict[staff.StaffId, list[worker_panes.WorkerPane]] = {}
                if pane_worker is not None:
                    observed[director.id] = [worker_panes.OpenWorker(pane_worker, "w2:p1", "worker-terminal", status)]
                with mock.patch.object(worker_panes, "observe_parents", return_value=observed):
                    result = self.tick(START + 300)
                if detached_status == "malformed":
                    malformed.unlink()
                    self.assertIn(f"stall-watch: detached runs: {director.name}: {malformed}: worker state unreadable",
                                  result.stderr)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"inspected showrunner/unit-one: {decision}", result.stdout)
                if command:
                    _ = self.process_rows.pop()
                if decision == "running":
                    self.assertEqual(self.sent(), [])
                    saved = cast(stall_watch.Stretch, json.loads(self.watches["unit-one"].stretch_path.read_text()))
                    self.assertEqual(saved["since"], START + 300)
                    supervisors.clear()
                    with mock.patch.object(worker_panes, "observe_parents", return_value={}):
                        fresh = self.tick(START + 301)
                    self.assertEqual(fresh.returncode, 0, fresh.stderr)
                    self.assertIn("inspected showrunner/unit-one: fresh", fresh.stdout)
                    self.assertEqual(self.sent(), [])
                else:
                    sent = self.sent()
                    self.assertEqual(len(sent), 2)
                    self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in sent}, {"bump", "tell"})

    def test_work_the_unit_started_outside_its_tree_prevents_a_bump(self) -> None:
        """A build a unit backgrounded is reparented away from its Claude but keeps the unit's marks."""
        for unit, bumps in (("unit-one", 0), ("unit-two", 2)):
            with self.subTest(unit=unit):
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.send_log.unlink(missing_ok=True)
                _ = self.tick(START)
                marks = {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": unit_session(unit)}
                worker = subprocess.Popen(MARKED_SLEEPER, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                          env={**os.environ, **marks})
                self.children.append(worker)
                self.process_rows.append(f"{worker.pid} 1 sleep 60")
                _ = self.tick(START + 300)
                self.assertEqual(len(self.sent()), bumps)
                _ = self.process_rows.pop()

    def test_detached_work_with_a_native_session_prevents_a_bump(self) -> None:
        worker = subprocess.Popen(MARKED_SLEEPER, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  env={**self.environment, "CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": unit_session("unit-one")})
        self.children.append(worker)
        self.process_rows.append(f"{worker.pid} 1 sleep 60")
        for at in (START, START + 300):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.sent(), [])
        _ = self.process_rows.pop()
        result = self.tick(START + 600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})

    def test_recent_transcript_or_subagent_activity_prevents_a_bump(self) -> None:
        _ = self.tick(START)
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        os.utime(transcript, (START + 100, START + 100))
        _ = self.tick(START + 300)
        self.assertEqual(self.sent(), [])
        os.utime(transcript, (START - 3600, START - 3600))
        subagent = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee" / "subagents" / "worker.jsonl"
        subagent.parent.mkdir(parents=True)
        _ = subagent.write_text("{}\n")
        os.utime(subagent, (START + 100, START + 100))
        _ = self.tick(START + 301)
        self.assertEqual(self.sent(), [])
        _ = self.tick(START + 401)
        self.assertEqual(len(self.sent()), 2)

    def test_transcript_activity_moves_unreported_idle_start_and_delivery_key(self) -> None:
        _ = self.tick(START)
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        os.utime(transcript, (START + 100, START + 100))
        _ = self.tick(START + 300)
        self.assertEqual(self.sent(), [])
        _ = self.tick(START + 399)
        self.assertEqual(self.sent(), [])
        _ = self.tick(START + 400)
        sent = self.sent()
        self.assertEqual(len(sent), 2)
        self.assertTrue(all(f":{START + 100}:" in item["key"] for item in sent))
        self.assertTrue(all("idle since 12:01 PDT" in item["text"] for item in sent))

    def test_transcript_reply_keeps_reported_stretch_and_failed_delivery_key(self) -> None:
        _ = self.fail_file.write_text(json.dumps([f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}"]))
        _ = self.tick(START)
        _ = self.tick(START + 300)
        first = self.sent()
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        os.utime(transcript, (START + 350, START + 350))
        _ = self.tick(START + 360)
        retry = self.sent()[2:]
        self.assertEqual(len(retry), 1)
        self.assertEqual(retry[0]["key"], next(item["key"] for item in first if item["key"].endswith(":tell")))

    def test_defunct_worker_process_does_not_count_as_running_work(self) -> None:
        _ = self.tick(START)
        claude_pid = self.unit_one_pid
        self.process_rows.append(f"999999 {claude_pid} bash scripts/agents/agent_bg.sh <defunct>")
        _ = self.tick(START + 300)
        self.assertEqual(len(self.sent()), 2)

    def test_process_descendants_stop_at_a_repeated_pid(self) -> None:
        director = self.unit_one_pid
        worker = stall_watch.Process(director + 1, director, "bash running")
        for cycle in (
            stall_watch.Process(director, director, "claude"),
            stall_watch.Process(director, worker.pid, "claude"),
        ):
            with self.subTest(parent=cycle.parent):
                # Bound this in-memory scan even when a regression repeats the cycle.
                guard = LauncherHangGuard("stall-watch process scan", wall_monotonic() - TEST_HANG_GUARD_SECS + 2)
                with guard.protect():
                    self.assertEqual(stall_watch.descendants(director, [cycle, worker]), [worker])

    def test_subagent_activity_counts_without_a_parent_transcript(self) -> None:
        _ = self.tick(START)
        (self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl").unlink()
        subagent = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee" / "subagents" / "worker.jsonl"
        subagent.parent.mkdir(parents=True)
        _ = subagent.write_text("{}\n")
        os.utime(subagent, (START + 100, START + 100))
        _ = self.tick(START + 300)
        self.assertEqual(self.sent(), [])

    def test_added_config_unit_is_watched_and_removed_unit_is_dropped(self) -> None:
        _ = self.tick(START)
        _ = self.unit("unit-two")
        self.configure({"showrunner": ["unit-one", "unit-two"]})
        _ = self.tick(START + 300)
        self.assertEqual(len(self.sent()), 2)
        _ = self.tick(START + 600)
        self.assertEqual(len(self.sent()), 4)
        self.assertEqual({item["key"] for item in self.sent()[2:]},
                         {f"stall-watch:{unit_session('unit-two')}:{START + 300}:bump",
                          f"stall-watch:{unit_session('unit-two')}:{START + 300}:tell"})
        self.configure({"showrunner": ["unit-one"]})
        self.panes["unit-two"]["pane"] = "— gate: changed\n"
        _ = self.tick(START + 901)
        _ = self.tick(START + 1201)
        self.assertEqual(len(self.sent()), 4)

    def test_standby_unit_is_skipped_until_its_mark_says_running(self) -> None:
        self.states["unit-one"] = "standing-by"
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 600).returncode, 0)
        self.assertEqual(self.sent(), [])
        self.assertFalse(self.watches["unit-one"].stretch_path.exists())
        self.states["unit-one"] = "running"
        self.assertEqual(self.tick(START + 601).returncode, 0)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.tick(START + 901).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()},
                         {"bump", "tell"})

    def test_finished_registry_unit_has_no_notice_or_stretch(self) -> None:
        self.configure_registered({"showrunner": [("unit-one", "run-finished")]})
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 600).returncode, 0)
        self.assertEqual(self.sent(), [])
        self.assertFalse(self.watches["unit-one"].stretch_path.exists())

    def test_a_retired_unit_is_skipped(self) -> None:
        self.retired.add("unit-one")
        self.configure({"showrunner": ["unit-one"]})
        first = self.tick(START)
        second = self.tick(START + 600)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(self.sent(), [])
        self.assertFalse(self.watches["unit-one"].stretch_path.exists())

    def test_a_unit_named_review_unit_is_bumped(self) -> None:
        self.configure_registered({"showrunner": [("review", "running")]})
        _ = self.unit("review")

        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 600).returncode, 0)
        sent = self.sent()
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in sent}, {"bump", "tell"})
        self.assertTrue(all(item["key"].startswith(f"stall-watch:{unit_session('review')}:") for item in sent), sent)

    def test_finished_units_are_skipped_while_a_running_unit_is_bumped(self) -> None:
        self.configure_registered({"showrunner": [
            ("build-report", "run-finished"),
            ("hook", "running"),
            ("notifier", "run-finished"),
        ]})
        for name in ("build-report", "hook", "notifier"):
            _ = self.unit(name)

        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 600).returncode, 0)
        sent = self.sent()
        self.assertEqual(len(sent), 2)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in sent}, {"bump", "tell"})
        self.assertTrue(all(item["key"].startswith(f"stall-watch:{unit_session('hook')}:") for item in sent))
        for name in ("build-report", "notifier"):
            self.assertFalse(self.watches[name].stretch_path.exists())

    def test_a_marked_session_of_a_unit_the_doc_does_not_list_is_not_watched(self) -> None:
        _ = self.panes.pop("unit-one")
        _ = self.unit("unit-one-extra")
        _ = self.tick(START)
        _ = self.tick(START + 600)
        self.assertEqual(self.sent(), [])

    def test_configured_showrunner_without_live_session_is_not_watched(self) -> None:
        showrunner = self.sessions / f"{os.getpid()}.json"
        record = cast(dict[str, object], json.loads(showrunner.read_text()))
        record["running"] = False
        _ = showrunner.write_text(json.dumps(record))
        _ = self.tick(START)
        _ = self.tick(START + 600)
        self.assertEqual(self.sent(), [])

    def test_unreadable_session_records_are_reported_and_the_unit_is_skipped(self) -> None:
        # The unit's own record cannot be read, which says nothing about whether its Claude runs.
        _ = (self.sessions / f"{self.unit_one_pid}.json").write_text(
            json.dumps({"pid": "unreadable", "sessionId": "", "name": "", "running": False}))
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"stall-watch: unit-one: the session record of pid {self.unit_one_pid} could not be read", result.stderr)
        self.assertEqual(self.tick(START + 600).returncode, 0)
        self.assertEqual(self.sent(), [])

    def test_a_showrunner_lookup_that_cannot_say_sends_nothing(self) -> None:
        self.environment["STALL_TEST_SESSION_ERRORS"] = json.dumps(["session:54c9fdb8-6dfc-55dd-8242-a523c2e9f81f"])
        # The script's exception handler, outside main(), formats this failure.
        _ = self.tick(START, subprocess_cli=True)
        result = self.tick(START + 600, subprocess_cli=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot tell whether session:54c9fdb8-6dfc-55dd-8242-a523c2e9f81f is running", result.stderr)
        self.assertEqual(self.sent(), [])

    def test_a_renamed_showrunner_is_still_told_of_its_stalled_unit(self) -> None:
        _ = self.record_session(os.getpid(), "54c9fdb8-6dfc-55dd-8242-a523c2e9f81f", "renamed-since-it-registered")
        _ = self.tick(START)
        _ = self.tick(START + 600)
        self.assertEqual([one["to"] for one in self.sent() if "idle since" in one["text"] and "bumped" in one["text"]],
                         [f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}"])

    def test_locked_tick_exits_without_sending(self) -> None:
        _ = self.tick(START)
        with (self.state / "lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.tick(START + 300)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.sent(), [])

    def test_failed_process_snapshot_keeps_pane_state_and_sends_pending_work_by_deadline(self) -> None:
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        self.assertEqual(self.tick(START).returncode, 0)
        saved = self.prompt_state().read_bytes()
        idle = next(path for path in self.state.glob("*.json") if path.suffixes == [".json"])
        saved_idle = idle.read_bytes()
        old = self.state / "old.prompt.json"
        stall_watch.save_prompt(old, stall_watch.PromptWait(session_id="stopped", created=START,
            key="old-alert", since=START, alerted=True, tool="", retiring=True))
        _ = self.watch_settings(prompt_grace_seconds="0", delivery_reserve_seconds="0.6",
                            sender_cleanup_seconds="0.2", sender_batch_seconds="1")
        relay = self.state / "pending.json"
        original = stall_watch.tick
        for fault in ("timeout", "exit"):
            with self.subTest(fault=fault):
                executable(self.bin / "ps", f"#!/usr/bin/env python3\nimport time\ntime.sleep({TEST_HANG_GUARD_SECS})\n"
                           if fault == "timeout" else "#!/bin/sh\nexit 7\n")
                began = time.monotonic()
                deadline = began + 1.5

                def bounded_tick(now: float, *, deadline: float) -> int:
                    return original(now, deadline=min(deadline, began + 1.5))

                stall_watch.save_stretch(relay, stall_watch.Stretch(pane_hash="pending", since=START,
                    bump_sent=False, tell_sent=False, reported_status=""))
                before = len(self.sent())
                pending = [stall_watch.Delivery(old, "retire", [sys.executable,
                    str(self.bin / "send.py"), "retire", "--key", "old-alert"]),
                    stall_watch.Delivery(relay, "bump", [sys.executable, str(self.bin / "send.py"),
                        "--key", "pending-relay", "--to", "fake", "--text", "pending"])]
                # The pending retire is independent of process liveness; inspection is not.
                with (mock.patch.object(stall_watch, "tick", side_effect=bounded_tick),
                      mock.patch.object(stall_watch, "reconcile_prompts", return_value=pending)):
                    result = self.tick(START + 300, real_ps=True)
                self.assertLessEqual(time.monotonic(), deadline)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stderr.count("stall-watch: process snapshot:"), 1, result.stderr)
                self.assertEqual(self.prompt_state().read_bytes(), saved)
                self.assertEqual(idle.read_bytes(), saved_idle)
                self.assertFalse(old.exists())
                deliveries = {item["key"]: item for item in self.sent()[before:]}
                self.assertEqual(set(deliveries), {"old-alert", "pending-relay"})
                self.assertEqual(deliveries["old-alert"]["command"], "retire")
                self.assertTrue(stall_watch.saved_stretch(relay)["bump_sent"])
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(stall_watch, "PS", str(self.bin / "missing-ps"))):
            snapshot = stall_watch.processes(deadline=time.monotonic() + 1)
        self.assertIsInstance(snapshot, stall_watch.ProcessSnapshotFailure)

    def test_sender_timeout_kills_a_grandchild_holding_the_output_pipe(self) -> None:
        script = self.root / "relay.py"
        pid_file = self.root / "grandchild.pid"
        lifeline = self.root / "grandchild-lifeline"
        os.mkfifo(lifeline)
        _ = script.write_text("import subprocess, sys\n"
            + "child = subprocess.Popen([sys.executable, '-c', 'import sys; open(sys.argv[1], \"rb\").read()', sys.argv[2]])\n"
            + "open(sys.argv[1], 'w').write(str(child.pid))\n"
            + "child.wait()\n")
        state = self.root / "retiring.prompt.json"
        _ = state.write_text("saved retire state\n")
        _ = self.watch_settings(sender_batch_seconds="0.4", sender_cleanup_seconds="0.4")
        errors = io.StringIO()
        command = [sys.executable, str(script), str(pid_file), str(lifeline)]
        processes: list[ManagedProcess[str]] = []
        real_start = cast(Callable[..., subprocess.Popen[str]], subprocess.Popen)

        def start(argv: list[str], *arguments: object, **options: object) -> subprocess.Popen[str] | ManagedProcess[str]:
            if argv != command:
                return real_start(argv, *arguments, **options)
            self.assertIs(options["start_new_session"], True)
            child = self.enterContext(launch(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
            processes.append(child)
            self.addCleanup(child.wait, timeout=TEST_HANG_GUARD_SECS)
            return child

        began = time.monotonic()
        deadline = began + 1.5
        with ExitStack() as cleanup:
            _ = cleanup.enter_context(lifeline.open("r+b", buffering=0))
            _ = cleanup.callback(lifeline.unlink)
            with (mock.patch.dict(os.environ, self.environment), redirect_stderr(errors),
                  mock.patch.object(subprocess, "Popen", side_effect=start),
                  mock.patch.object(stall_watch, "retry_cases")):
                stall_watch.send_all([stall_watch.Delivery(state, "retire", command)], START, deadline=deadline)
            self.assertLessEqual(time.monotonic(), deadline)
            self.assertEqual(errors.getvalue(), "stall-watch: retire: send timeout\n")
            self.assertEqual(state.read_text(), "saved retire state\n")
            self.assertTrue(pid_file.exists(), "the relay must start its pipe-holding descendant")
            pid = int(pid_file.read_text())
            try:
                descriptor = os.pidfd_open(pid)
            except ProcessLookupError:
                pass
            else:
                try:
                    _ = select.select([descriptor], [], [], max(0, deadline - time.monotonic()))
                finally:
                    os.close(descriptor)
            # A zombie is dead, awaiting the machine's init reaper, and cannot hold pipes.
            status = subprocess.run(["ps", "-p", str(pid), "-o", "stat="],
                capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertTrue(not status.stdout.strip() or status.stdout.strip().startswith("Z"), status.stdout)
            self.assertIsNotNone(processes[0].returncode)

    def test_invalid_sender_limits_recover_and_deliver_pending_work(self) -> None:
        git_environment = fixture_git_environment(self.root)
        _ = subprocess.run(["git", "-C", str(self.root), "init", "-q"], env=git_environment, check=True,
                           capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        _ = commit_repository(self.root, "Set sender limits", "stall_watch.conf", env=git_environment)
        reads = self.root / "reads"
        self.enterContext(conf_reads.record_reads(reads))
        self.environment["CONF_READ_LOG"] = str(reads)
        for key in ("sender_cleanup_seconds", "sender_batch_seconds"):
            for value in ("oops", "nan", "0"):
                with self.subTest(key=key, value=value):
                    _ = self.watch_settings(prompt_grace_seconds="120", delivery_reserve_seconds="0.5",
                                            **{key: value})
                    retiring = self.state / "old.prompt.json"
                    stall_watch.save_prompt(retiring, stall_watch.PromptWait(session_id="stopped",
                        created=START, key="old-alert", since=START, alerted=True, tool="", retiring=True))
                    relay = self.state / "pending.json"
                    stall_watch.save_stretch(relay, stall_watch.Stretch(pane_hash="pending", since=START,
                        bump_sent=False, tell_sent=False, reported_status=""))
                    pending = [stall_watch.Delivery(retiring, "retire", [sys.executable,
                        str(self.bin / "send.py"), "retire", "--key", "old-alert"]),
                        stall_watch.Delivery(relay, "bump", [sys.executable, str(self.bin / "send.py"),
                            "--key", "pending-relay", "--to", "fake", "--text", "pending"])]
                    original = stall_watch.tick
                    began = time.monotonic()
                    deadline = began + 5

                    def bounded_tick(now: float, *, deadline: float) -> int:
                        return original(now, deadline=min(deadline, began + 5))

                    before = len(self.sent())
                    with (mock.patch.object(stall_watch, "tick", side_effect=bounded_tick),
                          mock.patch.object(stall_watch, "reconcile_prompts", return_value=pending),
                          mock.patch.object(stall_watch, "sender_configuration",
                                            wraps=stall_watch.sender_configuration) as configuration):
                        result = self.tick(START)
                    self.assertLessEqual(time.monotonic(), deadline)
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(configuration.call_count, 1)
                    self.assertEqual(result.stderr.count("stall-watch: sender config:"), 1, result.stderr)
                    self.assertIn(key, result.stderr)
                    self.assertNotIn("process snapshot:", result.stderr)
                    self.assertFalse(retiring.exists())
                    self.assertTrue(stall_watch.saved_stretch(relay)["bump_sent"])
                    self.assertEqual({item["key"] for item in self.sent()[before:]},
                                     {"old-alert", "pending-relay"})
        self.assertIn("stall_watch", reads.read_text().splitlines())

    def test_sender_batch_and_cleanup_budgets_are_reread_from_config(self) -> None:
        for batch, cleanup, delivered in (("0.1", "0.1", False), ("1", "0.1", True),
                                          ("1", "0.75", False)):
            with self.subTest(batch=batch, cleanup=cleanup):
                _ = self.watch_settings(sender_batch_seconds=batch, sender_cleanup_seconds=cleanup)
                state = self.root / "retire-me.prompt.json"
                stall_watch.save_prompt(state, stall_watch.PromptWait(session_id="retired", created=START,
                    key="old", since=START, alerted=True, tool="", retiring=True))
                errors = io.StringIO()
                clock = [0.0]
                deadline = 0.8

                def relay_finishes(process: subprocess.Popen[str], work_deadline: float,
                                   cleanup_deadline: float) -> subprocess.CompletedProcess[str] | stall_watch.CommandFailure:
                    if work_deadline < 0.2:
                        clock[0] = cleanup_deadline
                        return stall_watch.CommandFailure("timeout")
                    clock[0] = 0.2
                    return subprocess.CompletedProcess(process.args, 0, "", "")

                with (mock.patch.dict(os.environ, self.environment), redirect_stderr(errors),
                      mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
                      mock.patch.object(subprocess, "Popen", return_value=mock.Mock(args=["relay"])),
                      mock.patch.object(stall_watch, "finish_process", side_effect=relay_finishes),
                      mock.patch.object(stall_watch, "retry_cases")):
                    stall_watch.send_all([stall_watch.Delivery(state, "retire",
                        ["relay"])], START, deadline=deadline)
                    self.assertLessEqual(time.monotonic(), deadline)
                self.assertEqual(state.exists(), not delivered)
                self.assertEqual(errors.getvalue(), "" if delivered else "stall-watch: retire: send timeout\n")

    def test_three_stalled_units_start_slow_sends_together(self) -> None:
        _ = self.unit("unit-two")
        _ = self.unit("unit-three")
        self.configure({"showrunner": ["unit-one", "unit-two", "unit-three"]})
        _ = self.tick(START)
        address = self.root / "send-barrier.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener, ThreadPoolExecutor(max_workers=1) as server:
            listener.bind(str(address))
            listener.listen(6)
            listener.settimeout(TEST_HANG_GUARD_SECS)

            def release() -> None:
                with ExitStack() as peers:
                    connections = [peers.enter_context(listener.accept()[0]) for _ in range(6)]
                    for connection in connections:
                        connection.sendall(b"+")

            event = server.submit(release)
            self.environment["STALL_TEST_SEND_BARRIER"] = str(address)
            try:
                result = self.tick(START + 300)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "", "every sender must complete the concurrency barrier")
                self.assertEqual(len(self.sent()), 6)
                event.result(timeout=TEST_HANG_GUARD_SECS)
            finally:
                with suppress(OSError):
                    listener.shutdown(socket.SHUT_RDWR)

    def test_bad_unheld_history_header_and_tail_do_not_affect_units(self) -> None:
        scan = unit_runs.held_by_session

        def damage() -> dict[str, list[str]]:
            folders = scan()
            _ = (self.root / "history/runs/unheld.jsonl").write_bytes(b"not JSON\n\xff\n")
            return folders

        with (mock.patch.object(unit_runs, "held_by_session", side_effect=damage),
              mock.patch.object(unit_lookup, "read_run_states", side_effect=AssertionError("eager history read"))):
            result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["inspected showrunner/unit-one: fresh"])
        self.assertEqual(self.sent(), [])

    def test_a_failed_session_scan_ends_the_tick_and_the_next_tick_scans_again(self) -> None:
        with (mock.patch.object(unit_lookup, "observed_session_labels", side_effect=OSError("fixture scan failed")) as scans,
              mock.patch.object(showrunners, "registered_showrunners") as discovery):
            first = self.tick(START)
            second = self.tick(START + 60)
        self.assertEqual(scans.call_count, 2)
        discovery.assert_not_called()
        for result in (first, second):
            self.assertIn("fixture scan failed", result.stderr)
            self.assertNotIn("inspected ", result.stdout)
        self.assertEqual(self.sent(), [])


if __name__ == "__main__":
    _ = unittest.main()
