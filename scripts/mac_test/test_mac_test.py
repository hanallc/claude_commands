#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Exercise Mac test commands and their real process coordination boundaries."""

from __future__ import annotations


from datetime import datetime, timedelta, timezone
from contextlib import ExitStack, chdir, contextmanager, redirect_stdout, redirect_stderr
from collections.abc import Callable, Generator, Mapping, Sequence
from enum import Enum
import io
import json
import fcntl
import socket
import os
import runpy
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import threading
import unittest
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, NotRequired, TypedDict, cast, final, override

from scripts.mac_test import command_capture
from scripts.build_queue import execution_identity
from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.lib import process_start as process_identity

from unittest import mock
from zoneinfo import ZoneInfo

from scripts.lint.memory_test_support import write_config_fixture, commit_config_fixture, config_environment

from scripts.production import hold_words, staff
from scripts.build_hold.build_hold_test_support import TERMINAL_CHILD, fixture_hold_words
from scripts.production.staff_test_support import fixture_list_producer, fixture_member, fixture_runtime_id, isolated_staff_file
from scripts.copies import remote_copy_records
from scripts.mac_test import claim_state, mac_test
from scripts.mac_test.offload_test_support import OffloadCommandFixture
from scripts.lib import conf
from scripts.lib import test_hang_guard
from scripts.message.unit_labels import UnitLabels

if TYPE_CHECKING:
    from scripts.buildlog.mac_idle_test_support import NotificationGuardedTestCase
    from scripts.production.cli_fixture import invoke_cli
else:
    from scripts.production.cli_fixture import invoke_cli
    from scripts.buildlog.mac_idle_test_support import NotificationGuardedTestCase


SCRIPT = Path(__file__).with_name("mac_test.py")
LOCAL_ZONE = ZoneInfo("America/New_York")
CI_JOB = "macOS: Compile and Test"
SKIPPED_REPORT_RUNS = 200


class RunState(TypedDict):
    claim_id: str
    episode: str
    attempt: str
    submitting_session: str
    pid: int
    proc_start: str
    what: str
    worktree: str
    since: str
    remote_host: NotRequired[str]
    cleanup_pending: NotRequired[bool]
    cleanup_previous_pid: NotRequired[int]
    cleanup_previous_proc_start: NotRequired[str]
    holder_session: NotRequired[str]
    idle_since: NotRequired[str]


class WaitingState(TypedDict):
    kind: str
    what: NotRequired[str]


class FreeMessageState(TypedDict):
    kind: str
    what: NotRequired[str]
    ended: NotRequired[str]


class GhRun(TypedDict):
    databaseId: int
    createdAt: NotRequired[str]
    headBranch: NotRequired[str]
    headSha: NotRequired[str]


class GhJob(TypedDict):
    name: str
    status: NotRequired[str]
    conclusion: NotRequired[str]


class GhFailure(TypedDict):
    match: str
    line: str
    status: int


class GhDelay(TypedDict):
    match: str
    seconds: float
    marker: str
    release: NotRequired[str]
    after: NotRequired[bool]


class GhFixture(TypedDict):
    variable: str
    queued: list[GhRun]
    in_progress: list[GhRun]
    created: list[GhRun]
    jobs: dict[str, list[GhJob]]
    failures: list[GhFailure]
    delays: list[GhDelay]
    graphql: NotRequired[dict[str, object]]


GH_STUB = r'''from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import time

root = Path(os.environ["MAC_TEST_STUB_DIR"])
fixture_path = root / "gh-fixture.json"
arguments = sys.argv[1:]
with (root / "gh.jsonl").open("a", encoding="utf-8") as output:
    output.write(json.dumps(arguments) + "\n")
fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
joined = " ".join(arguments)

def wait_on_delay(delay):
    (root / delay["marker"]).write_text("started\n", encoding="utf-8")
    release = delay.get("release")
    if release is None:
        time.sleep(float(delay["seconds"]))
    else:
        deadline = time.monotonic() + float(delay["seconds"])
        while not (root / release).exists() and time.monotonic() < deadline:
            time.sleep(0.01)

for delay in fixture["delays"]:
    if delay["match"] in joined and not delay.get("after", False):
        wait_on_delay(delay)
for failure in fixture["failures"]:
    if failure["match"] in joined:
        print(failure["line"], file=sys.stderr)
        raise SystemExit(int(failure["status"]))
if arguments[:2] == ["variable", "get"]:
    print(fixture["variable"])
elif arguments[:2] == ["variable", "set"]:
    body_index = arguments.index("--body") + 1
    fixture["variable"] = arguments[body_index]
    fixture_path.write_text(json.dumps(fixture), encoding="utf-8")
elif arguments[:2] == ["run", "list"]:
    status_index = arguments.index("--status") + 1
    print(json.dumps(fixture[arguments[status_index]]))
elif arguments[:2] == ["run", "view"]:
    print(json.dumps({"jobs": fixture["jobs"].get(arguments[2], [])}))
elif arguments[:2] == ["api", "graphql"]:
    query = next(value.removeprefix("query=") for value in arguments if value.startswith("query="))
    job = next(value.removeprefix("job=") for value in arguments if value.startswith("job="))
    assert "checkRuns(first: 1, filterBy: {checkName: $job, conclusions: [SKIPPED]})" in query
    assert "totalCount" in query
    data = {}
    for index, encoded in re.findall(r'batch(\d+): nodes\(ids: (\[.*?\])\)', query):
        ids = json.loads(encoded)
        assert 0 < len(ids) <= 100
        nodes = []
        for suite_id in reversed(ids):
            run_id = suite_id.removeprefix("suite-")
            count = sum(entry["name"] == job and entry.get("conclusion") == "skipped"
                        for entry in fixture["jobs"].get(run_id, []))
            nodes.append({"id": suite_id, "checkRuns": {"totalCount": count}})
        data["batch" + index] = nodes
    assert data
    print(json.dumps(fixture.get("graphql", {"data": data})))
elif arguments[0] == "api" and "/actions/workflows/" in arguments[1]:
    assert arguments[arguments.index("--method") + 1] == "GET"
    assert "per_page=100" in arguments and "--paginate" in arguments and "--slurp" in arguments
    assert "--jq" not in arguments
    assert any(value.startswith("created=>=") for value in arguments)
    runs = [{"id": run["databaseId"], "head_branch": run["headBranch"],
             "head_sha": run["headSha"], "check_suite_node_id": "suite-" + str(run["databaseId"])}
            for run in fixture["created"]]
    print(json.dumps([{"workflow_runs": runs[start:start + 100]}
                      for start in range(0, max(1, len(runs)), 100)]))
else:
    print("unexpected gh call: " + joined, file=sys.stderr)
    raise SystemExit(9)
for delay in fixture["delays"]:
    if delay["match"] in joined and delay.get("after", False):
        wait_on_delay(delay)
'''


SYSTEMD_STUB = r'''from __future__ import annotations

import json
import os
from pathlib import Path
import sys

root = Path(os.environ["MAC_TEST_STUB_DIR"])
arguments = sys.argv[1:]
with (root / "systemd-run.jsonl").open("a", encoding="utf-8") as output:
    output.write(json.dumps(arguments) + "\n")
status_file = root / "systemd-status"
status = int(status_file.read_text()) if status_file.exists() else 0
raise SystemExit(status)
'''


FIXTURE_CHILD_LIFETIME = r'''import os
import subprocess

writer_fd = int(os.environ["MAC_TEST_WRITER_FD"])
original_popen = subprocess.Popen

class FixtureChild(original_popen):
    def __init__(self, *args, **kwargs):
        kwargs["pass_fds"] = (*kwargs.get("pass_fds", ()), writer_fd)
        super().__init__(*args, **kwargs)

subprocess.Popen = FixtureChild

# Publish the contender's real flock request before it blocks behind GH.
import fcntl
from pathlib import Path
original_flock = fcntl.flock

def fixture_flock(fd, operation):
    marker = os.environ.get('MAC_TEST_LOCK_ATTEMPT')
    target = Path(os.environ['MAC_TEST_STATE_DIR']) / 'control.lock'
    if marker and operation == fcntl.LOCK_EX and target.exists():
        opened, expected = os.fstat(fd), target.stat()
        if (opened.st_dev, opened.st_ino) == (expected.st_dev, expected.st_ino):
            Path(marker).write_text('attempted\n')
    return original_flock(fd, operation)

fcntl.flock = fixture_flock
'''


SEND_STUB = r'''from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

TEST_HANG_GUARD_SECS = __TEST_HANG_GUARD_SECS__

root = Path(os.environ["MAC_TEST_STUB_DIR"])
arguments = sys.argv[1:]
with (root / "send.jsonl").open("a", encoding="utf-8") as output:
    output.write(json.dumps(arguments) + "\n")
(root / "send-started").write_text("started\n", encoding="utf-8")
hold_file = root / "send-hold"
if hold_file.exists():
    deadline = time.monotonic() + TEST_HANG_GUARD_SECS
    while not (root / "send-continue").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
delay_file = root / "send-delay"
if delay_file.exists():
    time.sleep(float(delay_file.read_text()))
status_file = root / "send-status"
status = int(status_file.read_text()) if status_file.exists() else 0
if status not in (0, 1):
    raise SystemExit(status)
target = arguments[arguments.index("--to") + 1]
key = arguments[arguments.index("--key") + 1]
delivered_keys_path = root / "send-keys.json"
delivered_keys = (
    json.loads(delivered_keys_path.read_text(encoding="utf-8"))
    if delivered_keys_path.exists()
    else []
)
delivery_key = [target, key]
if delivery_key in delivered_keys:
    raise SystemExit(1)
if status == 1:
    raise SystemExit(1)
delivered_keys.append(delivery_key)
delivered_keys_path.write_text(json.dumps(delivered_keys), encoding="utf-8")
with (root / "send-delivered.jsonl").open("a", encoding="utf-8") as output:
    output.write(json.dumps(arguments) + "\n")
'''.replace("__TEST_HANG_GUARD_SECS__", str(test_hang_guard.TEST_HANG_GUARD_SECS))


SESSIONS_STUB = r'''from __future__ import annotations

import json
import os
from pathlib import Path
import sys

root = Path(os.environ["MAC_TEST_STUB_DIR"])
with (root / "sessions.jsonl").open("a", encoding="utf-8") as output:
    output.write(json.dumps(sys.argv[1:]) + "\n")
if (root / "session-missing").exists():
    raise SystemExit(1)
print(root / "session.sock")
'''


class HoldEventRecord(TypedDict):
    target: str
    event: str
    hold_key: str
    holder: str
    reason: str
    at: str
    until: str


@final
class MacTestCommandTests(NotificationGuardedTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root = Path()
        self.state_directory = Path()
        self.stub_directory = Path()
        self.bin_directory = Path()
        self.config_path = Path()
        self.environment: dict[str, str] = {}
        self.children: list[subprocess.Popen[str]] = []
        self.writer_read_fd = -1
        self.writer_write_fd = -1
        self.gh: GhFixture = {
            "variable": "true",
            "queued": [],
            "in_progress": [],
            "created": [],
            "jobs": {},
            "failures": [],
            "delays": [],
        }

    @override
    def setUp(self) -> None:
        super().setUp()
        from scripts.build_hold.build_hold_test_support import terminal_fixture

        terminal_fixture(self)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "proc").mkdir()
        self.state_directory = self.root / "state"
        self.stub_directory = self.root / "stubs"
        self.bin_directory = self.root / "bin"
        self.config_path = self.root / "mac_test.conf"
        self.stub_directory.mkdir()
        self.bin_directory.mkdir()
        self.write_executable(self.bin_directory / "gh", GH_STUB)
        self.write_executable(self.bin_directory / "systemd-run", SYSTEMD_STUB)
        send_stub = self.stub_directory / "send.py"
        sessions_stub = self.stub_directory / "sessions.py"
        self.write_executable(send_stub, SEND_STUB)
        self.write_executable(sessions_stub, SESSIONS_STUB)
        self.write_config()
        self.sync_gh()
        self.environment = {
            **{
                name: value
                for name, value in os.environ.items()
                if name != "CLAUDE_CODE_SESSION_ID"
            },
            **config_environment(self.root),
            "HOME": str(self.root),
            "PATH": f"{self.bin_directory}{os.pathsep}{os.environ['PATH']}",
            "MAC_TEST_STATE_DIR": str(self.state_directory),
            "MAC_TEST_CONFIG": str(self.config_path), "CONF_DIR": str(Path(self.config_path).parent),
            "MAC_TEST_SEND": str(send_stub),
            "MAC_TEST_SESSIONS": str(sessions_stub),
            "MAC_TEST_STUB_DIR": str(self.stub_directory),
            "MAC_TEST_HANG_GUARD_SECS": str(test_hang_guard.TEST_HANG_GUARD_SECS),
            "MAC_TEST_WATCH_INTERVAL_S": "0.05",
            "TZ": "America/New_York",
            "USER_ZONE": "America/New_York",
            "BUILDLOG_DIR": str(self.root / "buildlog"),
            "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions"),
            "BUILD_HOLD_DIR": str(self.root / "holders"),
            "BUILD_HOLD_RELEASE_DIR": str(self.root / "release"),
            "STAFF_FILE": str(self.root / "staff.json"),
            "UNIT_RUN_DIR": "", "UNIT_SESSION_DIR": "",
            "PLAN_DELEGATE_BOARD_DIR": "", "PLAN_DELEGATE_SESSION_DIR": "",
            "BUILDLOG_CALL_ID": "", "BUILDLOG_CALLER": "",
        }
        self.environment.update(interpreter_cache_environment(self.root / "cache"))
        self.children = []
        child_lifetime = self.root / "child-lifetime"
        child_lifetime.mkdir()
        _ = (child_lifetime / "sitecustomize.py").write_text(FIXTURE_CHILD_LIFETIME)
        self.writer_read_fd, self.writer_write_fd = os.pipe()
        self.environment["MAC_TEST_WRITER_FD"] = str(self.writer_write_fd)
        self.environment["PYTHONPATH"] = str(child_lifetime) + os.pathsep + os.environ.get("PYTHONPATH", "")
        self.addCleanup(self.wait_for_fixture_writers)

    @override
    def tearDown(self) -> None:
        for child in reversed(self.children):
            self.stop_child(child)

    def wait_for_fixture_writers(self) -> None:
        if self.writer_write_fd < 0:
            return
        os.close(self.writer_write_fd)
        self.writer_write_fd = -1
        try:
            readable, _, _ = select.select([self.writer_read_fd], [], [], test_hang_guard.TEST_HANG_GUARD_SECS)
            self.assertTrue(readable, "Fixture descendants did not finish before directory cleanup")
            self.assertEqual(os.read(self.writer_read_fd, 1), b"")
        finally:
            os.close(self.writer_read_fd)
            self.writer_read_fd = -1

    def write_executable(self, path: Path, source: str) -> None:
        _ = path.write_text("#!/usr/bin/env python3\n" + source, encoding="utf-8")
        path.chmod(0o755)

    def write_config(self, *, mac_enabled: str | None = None, **changes: str | None) -> None:
        if mac_enabled is not None:
            _ = write_config_fixture(self.config_path.with_name("build_targets.conf"), f"enabled.mac={mac_enabled}\n")
        values: dict[str, str] = {
            "ci_repo": "hanallc/hana",
            "ci_variable": "MACOS_CI",
            "ci_workflow": "ci.yml",
            "ci_job": CI_JOB,
            # Long enough for the Python gh stand-in under load; a test about
            # the limit sets its own.
            "gh_timeout_s": str(test_hang_guard.TEST_HANG_GUARD_SECS),
            "block_max_hours": "2",
            "block_warn_minutes": "15",
        }
        for name, value in changes.items():
            if value is None:
                _ = values.pop(name, None)
            else:
                values[name] = value
        _ = write_config_fixture(self.config_path, "".join(f"{name}={value}\n" for name, value in values.items()), template="mac_test")
        removed = {key for key, value in changes.items() if value is None}
        if removed:
            _ = self.config_path.write_text("\n".join(line for line in self.config_path.read_text().splitlines()
                if line.partition("=")[0].strip() not in removed) + "\n")

    def sync_gh(self) -> None:
        _ = (self.stub_directory / "gh-fixture.json").write_text(
            json.dumps(self.gh), encoding="utf-8"
        )

    def command(
        self,
        *arguments: str,
        environment: dict[str, str] | None = None,
        timeout: float = test_hang_guard.TEST_HANG_GUARD_SECS,
        subprocess_cli: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        selected_environment = self.environment if environment is None else environment
        if subprocess_cli:
            return subprocess.run(
                [sys.executable, str(SCRIPT), *arguments], cwd=self.root,
                env=selected_environment, stdin=subprocess.DEVNULL, capture_output=True,
                text=True, check=False, timeout=timeout, pass_fds=(self.writer_write_fd,))
        real_run = subprocess.run
        real_record = mac_test.start_hold_recorder
        real_popen = subprocess.Popen

        def launch(command: list[str], *, stdin: int, stdout: int, stderr: int,
                   start_new_session: bool, close_fds: bool) -> subprocess.Popen[bytes]:
            return real_popen(command, stdin=stdin, stdout=stdout, stderr=stderr,
                              start_new_session=start_new_session, close_fds=close_fds,
                              pass_fds=(self.writer_write_fd,))

        def record(event: mac_test.MacBlockEvent) -> None:
            # Keep the production detached recorder and reap thread. The pipe
            # still proves every fixture writer has exited before cleanup.
            with mock.patch.object(subprocess, "Popen", side_effect=launch):
                real_record(event)

        def run(command: list[str], *, capture_output: bool = False, text: bool = False,
                check: bool = False, timeout: float | None = None, cwd: str | Path | None = None,
                env: Mapping[str, str] | None = None, stdin: int | None = None, stdout: int | None = None,
                stderr: int | None = None) -> subprocess.CompletedProcess[str]:
            script = self.bin_directory / command[0]
            stub_arguments = command[1:]
            for name in ("sessions.py", "send.py"):
                if command[:2] == [str(SCRIPT.resolve().parents[1] / "lib/py"), str(self.stub_directory / name)]:
                    # Tests of blocked/timed-out delivery keep the actual child.
                    if name == "send.py" and any((self.stub_directory / flag).exists()
                                                for flag in ("send-hold", "send-delay")):
                        break
                    script = self.stub_directory / name
                    stub_arguments = command[2:]
            if script in (self.bin_directory / "gh", self.bin_directory / "systemd-run",
                          self.stub_directory / "sessions.py", self.stub_directory / "send.py") and script.exists():
                module = ModuleType("mac_test_fixture_tool")
                module.__file__ = str(script)

                def main() -> int:
                    _ = runpy.run_path(str(script), run_name="__main__")
                    return 0

                return invoke_cli(module, main, stub_arguments, os.environ if env is None else env, self.root)
            return real_run(command, capture_output=capture_output, text=text, check=check,
                            timeout=timeout, cwd=cwd, env=env, stdin=stdin, stdout=stdout, stderr=stderr)

        with (ExitStack() as stack, mock.patch.object(subprocess, "run", side_effect=run),
              mock.patch.object(mac_test, "start_hold_recorder", side_effect=record)):
            if (arguments[:1] == ("block",) and not self.children
                    and not (self.state_directory / "run.json").exists()
                    and not (self.state_directory / "claims").exists()
                    and not (Path(selected_environment["BUILDLOG_DIR"]) / "admission/state.json").exists()):
                from scripts.build_hold import build_hold

                # Load the enforcer before the patch so its default arguments keep the real process table.
                _ = build_hold.hold_enforcer()
                _ = stack.enter_context(mock.patch.object(build_hold, "PROC_ROOT", self.root / "proc"))
            return invoke_cli(mac_test, mac_test.main, list(arguments), selected_environment, self.root)

    def start_command(
        self, *arguments: str, environment: dict[str, str] | None = None
    ) -> subprocess.Popen[str]:
        command = [sys.executable]
        if arguments[0] == "unblock":
            command.extend(["-c", TERMINAL_CHILD + "from scripts.mac_test import mac_test\nsys.exit(mac_test.main())"])
        process = subprocess.Popen(
            [*command, str(SCRIPT), *arguments],
            cwd=self.root,
            env=self.environment if environment is None else environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            pass_fds=(self.writer_write_fd,),
        )
        self.children.append(process)
        return process

    def start_child(self, name: bytes = b"mac ) test") -> subprocess.Popen[str]:
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import ctypes, time; "
                    + f"ctypes.CDLL(None).prctl(15, {name!r}); "
                    + f"time.sleep({test_hang_guard.TEST_HANG_GUARD_SECS})"
                ),
            ],
            cwd=self.root,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        self.children.append(child)
        deadline = time.monotonic() + test_hang_guard.TEST_HANG_GUARD_SECS
        process_name = b""
        while time.monotonic() < deadline:
            stat = Path(f"/proc/{child.pid}/stat").read_bytes()
            process_name = stat[stat.find(b"(") + 1 : stat.rfind(b")")]
            if process_name == name:
                break
            time.sleep(0.01)
        self.assertEqual(process_name, name)
        return child

    def stop_child(self, child: subprocess.Popen[str]) -> None:
        if child.poll() is None:
            child.terminate()
            try:
                _ = child.wait(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
            except subprocess.TimeoutExpired:
                child.kill()
                _ = child.wait(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        if child.stdout is not None:
            child.stdout.close()
        if child.stderr is not None:
            child.stderr.close()

    def assert_command(
        self,
        result: subprocess.CompletedProcess[str],
        returncode: int,
        stdout: str,
        stderr: str = "",
    ) -> None:
        self.assertEqual(result.returncode, returncode, result.stdout + result.stderr)
        self.assertEqual(result.stdout, stdout)
        self.assertEqual(result.stderr, stderr)

    def run_state(self) -> RunState:
        return cast(
            RunState,
            json.loads((self.state_directory / "run.json").read_text(encoding="utf-8")),
        )

    def release_record(self, record: RunState, *, pid: int | None = None) -> subprocess.CompletedProcess[str]:
        return self.command("release", "--pid", str(record["pid"] if pid is None else pid),
                            "--claim-id", record["claim_id"], "--episode", record["episode"],
                            "--attempt", record["attempt"])

    def release_claim(self, pid: int) -> subprocess.CompletedProcess[str]:
        paths = [self.state_directory / "run.json", *sorted((self.state_directory / "claims").glob("*.json"))]
        for path in paths:
            if not path.exists():
                continue
            try:
                record = cast(RunState, json.loads(path.read_text()))
            except json.JSONDecodeError:
                continue
            if record.get("pid") == pid:
                return self.release_record(record)
        return self.command("release", "--pid", str(pid), "--claim-id", "absent-claim",
                            "--episode", "absent-episode", "--attempt", "absent-attempt")

    def block_state(self) -> dict[str, object]:
        return cast(
            dict[str, object],
            json.loads((self.state_directory / "block.json").read_text(encoding="utf-8")),
        )

    def save_old_block_words(self, block: dict[str, object]) -> None:
        block["words"] = hold_words.words_record(fixture_hold_words())
        _ = (self.state_directory / "block.json").write_text(json.dumps(block), encoding="utf-8")

    def write_block(
        self,
        *,
        holder: str = "alice",
        reason: str = "release work",
        since: datetime | None = None,
        expires: datetime | None = None,
        session: str | None = None,
        showrunner: str | None = None,
        state: str = "active",
        waiting_on: WaitingState | None = None,
        free_message: FreeMessageState | None = None,
        ci: str = "off_by_this_block",
    ) -> dict[str, object]:
        since = since or datetime.now(timezone.utc)
        expires = expires or since + timedelta(hours=4)
        record: dict[str, object] = {
            "version": 2,
            "holder": holder,
            "for": reason,
            "since": since.isoformat(timespec="seconds"),
            "expires": expires.isoformat(timespec="seconds"),
            "session": session,
            "showrunner": showrunner,
            "state": state,
            "ci": ci,
        }
        if waiting_on is not None:
            record["waiting_on"] = waiting_on
        if free_message is not None:
            record["free_message"] = free_message
        self.state_directory.mkdir(parents=True, exist_ok=True)
        _ = (self.state_directory / "block.json").write_text(
            json.dumps(record), encoding="utf-8"
        )
        return record

    def logged_arguments(self, name: str) -> list[list[str]]:
        path = self.stub_directory / f"{name}.jsonl"
        if not path.exists():
            return []
        return [
            cast(list[str], json.loads(line))
            for line in path.read_text(encoding="utf-8").splitlines()
        ]

    def clear_log(self, name: str) -> None:
        (self.stub_directory / f"{name}.jsonl").unlink(missing_ok=True)

    def wait_for_path(self, path: Path, timeout: float = test_hang_guard.TEST_HANG_GUARD_SECS) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists():
                return
            time.sleep(0.01)
        self.fail(f"timed out waiting for {path}")

    def wait_for_log_count(self, name: str, count: int, timeout: float = test_hang_guard.TEST_HANG_GUARD_SECS) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if len(self.logged_arguments(name)) >= count:
                return
            time.sleep(0.01)
        self.fail(f"timed out waiting for {count} {name} calls")

    def wait_for_free_message(
        self, expected: FreeMessageState, timeout: float = test_hang_guard.TEST_HANG_GUARD_SECS
    ) -> dict[str, object]:
        deadline = time.monotonic() + timeout
        block = self.block_state()
        while block.get("free_message") != expected:
            if time.monotonic() >= deadline:
                self.fail(f"timed out waiting for the free message {expected}: {block}")
            time.sleep(0.01)
            block = self.block_state()
        return block

    def local_time(self, instant: str, include_day: bool = False) -> str:
        format_string = "%a %H:%M %Z" if include_day else "%H:%M %Z"
        return datetime.fromisoformat(instant).astimezone(LOCAL_ZONE).strftime(format_string)

    def expiry_line(self, block: dict[str, object]) -> str:
        expires = cast(str, block["expires"])
        return (
            f"It lifts by itself at {self.local_time(expires, include_day=True)} "
            + "unless you run block again.\n"
        )

    def assert_utc_time(self, value: str) -> None:
        parsed = datetime.fromisoformat(value)
        self.assertEqual(parsed.utcoffset(), timedelta(0))

    def claim(self, child: subprocess.Popen[str], what: str = "alpha tests") -> None:
        self.assert_command(
            self.command("claim", "--pid", str(child.pid), "--what", what),
            0,
            "claimed\n",
        )

    def active_block(self, holder: str = "alice", reason: str = "release work") -> dict[str, object]:
        result = self.command("block", "--hours", "1", "--holder", holder, "--for", reason)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return self.block_state()

    def gh_calls(self, fragment: str) -> int:
        return sum(fragment in " ".join(call) for call in self.logged_arguments("gh"))

    def read_fixture_variable(self) -> str:
        values = cast(
            dict[str, object],
            json.loads(
                (self.stub_directory / "gh-fixture.json").read_text(encoding="utf-8")
            ),
        )
        return cast(str, values["variable"])


    def test_shared_copy_folder_takes_the_mirror_name_of_its_source_checkout(self) -> None:
        # copies.py puts a prepared or merged copy at <tool folder>/copies-source/source as a shared clone.
        origin = "https://fixture.invalid/hana"
        source = self.repository("hana")
        copy = self.root / "tmp" / "copies-source" / "source"
        _ = subprocess.run(["git", "-C", str(source), "remote", "add", "origin", origin], env=self.environment, check=True)
        _ = subprocess.run(["git", "clone", "-q", "--shared", "--no-checkout", str(source), str(copy)],
                           env=self.environment, check=True)
        _ = subprocess.run(["git", "-C", str(copy), "remote", "set-url", "origin", origin], env=self.environment, check=True)
        # copies.clone makes a task clone as a shared clone too, so a copy of it borrows twice.
        task = self.root / "scratch" / "clone-task.hana"
        task_copy = self.root / "task-tmp" / "copies-source" / "source"
        _ = subprocess.run(["git", "clone", "-q", "--shared", "--no-checkout", str(source), str(task)],
                           env=self.environment, check=True)
        _ = subprocess.run(["git", "-C", str(task), "remote", "set-url", "origin", origin], env=self.environment, check=True)
        _ = subprocess.run(["git", "clone", "-q", "--shared", "--no-checkout", str(task), str(task_copy)],
                           env=self.environment, check=True)
        _ = subprocess.run(["git", "-C", str(task_copy), "remote", "set-url", "origin", origin],
                           env=self.environment, check=True)
        expected = claim_state.mac_repository_identity(str(source))
        assert isinstance(expected, claim_state.MacMirrorIdentity)
        for checkout in (copy, task, task_copy):
            with self.subTest(checkout=checkout.relative_to(self.root)):
                mirror = claim_state.mac_repository_identity(str(checkout))
                assert isinstance(mirror, claim_state.MacMirrorIdentity)
                self.assertEqual((mirror.mirror_name, mirror.key), ("hana", expected.key))

    def test_status_without_block_reports_all_switch_results(self) -> None:
        on = self.command("status", subprocess_cli=True)
        self.assert_command(on, 0, "free\nno block\nCI's Mac switch: on\n")

        self.gh["variable"] = "false"
        self.sync_gh()
        off = self.command("status")
        self.assert_command(
            off, 0, "free\nno block\nCI's Mac switch: off (set elsewhere)\n"
        )

        self.gh["failures"] = [
            {"match": "variable get", "line": "network unavailable", "status": 1}
        ]
        self.sync_gh()
        unknown = self.command("status")
        self.assert_command(
            unknown,
            0,
            "free\nno block\nCI's Mac switch: unknown (network unavailable)\n",
        )

    def test_missing_configuration_recovers_history_and_refuses_without_it(self) -> None:
        commit_config_fixture(self.config_path)
        for missing_file in (False, True):
            with self.subTest(missing_file=missing_file):
                self.write_config()
                if missing_file:
                    self.config_path.unlink()
                else:
                    self.write_config(ci_repo=None)
                errors = io.StringIO()
                with mock.patch.dict(os.environ, self.environment), redirect_stderr(errors):
                    config = mac_test.read_config()
                self.assertEqual(config.ci_repo, "hanallc/hana")
                self.assertIn("warning:", errors.getvalue())
                self.assertIn(str(self.config_path), errors.getvalue())
        empty = self.root / "no-history"
        empty.mkdir()
        with mock.patch.dict(os.environ, {"CONF_DIR": str(empty)}), redirect_stderr(io.StringIO()), self.assertRaises(conf.Unusable):
            _ = mac_test.read_config()

    def test_claim_release_and_process_name_behavior_remain_local(self) -> None:
        first = self.start_child(b"mac \xff test")
        second = self.start_child()
        worktree = self.root / "alpha"
        claimed = self.command(
            "claim",
            "--pid",
            str(first.pid),
            "--what",
            "alpha tests",
            "--worktree",
            str(worktree),
        )
        self.assert_command(claimed, 0, "claimed\n")
        run = self.run_state()
        self.assertEqual(run["pid"], first.pid)
        self.assertEqual(run["what"], "alpha tests")
        self.assertEqual(run["worktree"], str(worktree))
        self.assert_utc_time(run["since"])

        busy = self.command("claim", "--pid", str(second.pid), "--what", "beta tests")
        expected_time = datetime.fromisoformat(run["since"]).astimezone(LOCAL_ZONE).strftime("%H:%M")
        self.assert_command(busy, 11, f"busy: alpha tests since {expected_time}\n")

        self.clear_log("gh")
        self.assert_command(self.release_claim(first.pid), 0, "")
        self.assertEqual(self.logged_arguments("gh"), [])
        self.assertEqual(self.logged_arguments("send"), [])
        self.assertFalse((self.state_directory / "run.json").exists())
        from scripts.build_queue import admission_wire as wire, placement
        from scripts.build_hold.owning_session import NoOwningSession

        assignment = placement.PlacementAssignment("import-episode", "import-attempt",
            placement.PlacementDestination("mac", "mac", "fixture-host", mac_test.WHOLE_MAC),
            execution_identity.SourceKeyUnavailable("the import test has no source tree"),
            placement.SubmittingOwner("fixture-host", first.pid, run["proc_start"]), NoOwningSession(), 1.0)
        saved_assignment = self.root / "assignment.json"
        _ = saved_assignment.write_text(wire.encode_reply(wire.Assignment(assignment)))
        for action, flags in (("claim", ()), ("release", ()),
                              ("claim", ("--assignment", saved_assignment.read_text())), ("release", ()),
                              ("claim", ("--assignment-file", str(saved_assignment))), ("release", ())):
            with self.subTest(action=action, flags=flags, imports="local"):
                arguments = [action, "--pid", str(first.pid), *flags]
                if action == "claim":
                    arguments += ["--what", "import check", "--worktree", str(worktree)]
                else:
                    if not (self.state_directory / "run.json").exists():
                        self.assert_command(self.command("claim", "--pid", str(first.pid), "--what", "import release"), 0, "claimed\n")
                    current = self.run_state()
                    arguments += ["--claim-id", current["claim_id"], "--episode", current["episode"],
                                  "--attempt", current["attempt"]]
                program = '''
import importlib.abc
import runpy
import sys

blocked = {"scripts.build_queue.admission_protocol", "scripts.build_queue.admission_records",
           "scripts.buildlog.sync", "scripts.buildlog.health", "scripts.buildlog.record"}
class LocalCommandImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in blocked:
            raise AssertionError("unused command import: " + fullname)
sys.meta_path.insert(0, LocalCommandImports())
sys.argv = sys.argv[1:]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
finally:
    assert not blocked.intersection(sys.modules), "unused command modules remain loaded"
'''
                result = subprocess.run([sys.executable, "-c", program, str(SCRIPT), *arguments],
                    cwd=self.root, env=self.environment, stdin=subprocess.DEVNULL, capture_output=True,
                    text=True, timeout=test_hang_guard.TEST_HANG_GUARD_SECS, pass_fds=(self.writer_write_fd,))
                self.assert_command(result, 0, "claimed\n" if action == "claim" else "")

    def kept_claim(self, host: str = "previous-mac") -> RunState:
        owner = self.start_child()
        claimed = self.command("claim", "--pid", str(owner.pid), "--what", "older tests",
                               "--worktree", str(self.root / "older"))
        self.assert_command(claimed, 0, "claimed\n")
        record: RunState = {**self.run_state(), "remote_host": host}
        mac_test.write_json(self.state_directory / "run.json", dict(record))
        self.stop_child(owner)
        return record

    def test_claims_record_each_mac_verb_and_workspace_scope(self) -> None:
        worktree = self.repository("hana")
        owner = self.start_child()
        for verb in ("nextest", "check", "clippy", "mend-check", "doc"):
            with self.subTest(verb=verb):
                claim = self.command("claim", "--pid", str(owner.pid), "--what", f"{verb} workspace",
                                     "--worktree", str(worktree))
                self.assert_command(claim, 0, "claimed\n")
                self.assertEqual(self.repository_claim("hana")["what"], f"{verb} workspace")
                self.assertIn(f"running: {verb} workspace", self.command("status").stdout)
                self.assert_command(self.release_claim(owner.pid), 0, "")

    def test_remote_claim_outlives_its_owner_and_remains_live_to_state_readers(self) -> None:
        record = self.kept_claim()
        paths = mac_test.StatePaths(self.state_directory)
        with mock.patch("subprocess.run", side_effect=AssertionError("State reads stay local")), \
             mock.patch("subprocess.Popen", side_effect=AssertionError("State reads stay local")):
            decoded = mac_test.read_run(paths.run)
            self.assertNotIsInstance(decoded, mac_test.NoRun)
            if not isinstance(decoded, mac_test.NoRun):
                self.assertTrue(mac_test.run_is_live(decoded))
                self.assertEqual(decoded["what"], record["what"])
                self.assertEqual(decoded["since"], record["since"])
            self.assertEqual([claim.record for claim in mac_test.live_claims(paths)], [decoded])
        self.assertEqual(self.run_state(), record)

    def test_claim_records_holder_session_and_starts_checkout_watcher(self) -> None:
        owner = self.start_child()
        environment = {**self.environment, "CLAUDE_CODE_SESSION_ID": "holder-session"}
        self.assert_command(self.command("claim", "--pid", str(owner.pid), "--what", "alpha tests",
                                         environment=environment), 0, "claimed\n")
        self.assertEqual(self.run_state().get("holder_session"), "holder-session")
        calls = self.logged_arguments("systemd-run")
        self.assertEqual(len(calls), 1)
        arguments = calls[0]
        self.assertEqual(arguments[:5], ["--user", "--collect", "--quiet", "--no-block", "--unit"])
        self.assertTrue(arguments[5].startswith("mac-test-claim-watch-"))
        self.assertEqual(arguments[-3:], [str(SCRIPT.resolve().parents[1] / "lib/py"), str(SCRIPT.resolve()), "watch-claim"])
        self.assertIn(f"--setenv=MAC_TEST_STATE_DIR={self.state_directory}", arguments)
        self.assertIn(f"MAC_TEST_CONFIG={self.config_path}", arguments)

    def test_claim_records_worker_owning_session_and_omits_unknown_holder(self) -> None:
        owner = self.start_child()
        board = str(self.root / "run")
        with isolated_staff_file(self.root / "staff.json", self.environment):
            director = fixture_member("showrunner", name="worker-owner")
            _ = staff.set_run(director.id, staff.OpenRun(Path(board)))
        environment = {**self.environment, "CLAUDE_CODE_SESSION_ID": "",
                       "UNIT_RUN_DIR": board, "UNIT_SESSION_DIR": ""}
        self.assert_command(self.command("claim", "--pid", str(owner.pid), "--what", "worker tests",
                                         environment=environment), 0, "claimed\n")
        self.assertEqual(self.run_state().get("holder_session"), director.current_session)
        self.assert_command(self.release_claim(owner.pid), 0, "")
        environment = {**self.environment, "CLAUDE_CODE_SESSION_ID": "",
                       "UNIT_RUN_DIR": "", "UNIT_SESSION_DIR": ""}
        self.assert_command(self.command("claim", "--pid", str(owner.pid), "--what", "unowned tests",
                                         environment=environment), 0, "claimed\n")
        self.assertNotIn("holder_session", self.run_state())

    def unit_environment(self, session: str) -> dict[str, str]:
        run = str(self.root / "unit-run")
        with isolated_staff_file(self.root / "staff.json", self.environment):
            director = fixture_member("showrunner", name="unit-director", runtime_id=session)
            _ = staff.set_run(director.id, staff.OpenRun(Path(run)))
        return {**self.environment, "UNIT_RUN_DIR": run,
                "CLAUDE_CODE_SESSION_ID": "worker-session"}

    def test_active_and_pending_blocks_admit_their_session_claims(self) -> None:
        owner = self.start_child()
        environment = {**self.environment, "CLAUDE_CODE_SESSION_ID": "session-a"}
        for state in ("active", "pending"):
            with self.subTest(state=state):
                _ = self.write_block(session="session-a", state=state,
                                     waiting_on={"kind": "ci_job"} if state == "pending" else None,
                                     free_message={"kind": "not_needed"} if state == "active" else None)
                self.assert_command(self.command("claim", "--pid", str(owner.pid), "--what", "own tests",
                                                 environment=environment), 0, "claimed\n")
                self.assertEqual(self.run_state().get("holder_session"), "session-a")
                self.assert_command(self.release_claim(owner.pid), 0, "")

    def test_unit_worker_claim_uses_director_identity_for_block_and_record(self) -> None:
        owner = self.start_child()
        environment = self.unit_environment(fixture_runtime_id("session-a"))
        _ = self.write_block(session=fixture_runtime_id("session-a"), free_message={"kind": "not_needed"})
        self.assert_command(self.command("claim", "--pid", str(owner.pid), "--what", "unit tests",
                                         environment=environment), 0, "claimed\n")
        self.assertEqual(self.run_state().get("holder_session"), fixture_runtime_id("session-a"))

    def test_block_refuses_other_and_unknown_sessions_without_writing_claims(self) -> None:
        owner = self.start_child()
        _ = self.write_block(session="session-a", free_message={"kind": "not_needed"})
        for session in ("session-b", ""):
            with self.subTest(session=session):
                environment = {**self.environment, "CLAUDE_CODE_SESSION_ID": session}
                self.assert_command(self.command("claim", "--pid", str(owner.pid), "--what", "other tests",
                                                 environment=environment), 10, "blocked by alice: release work\n")
                self.assertFalse((self.state_directory / "run.json").exists())

    def test_holder_queue_block_refuses_claims_from_every_session(self) -> None:
        owner = self.start_child()
        _ = self.write_block(free_message={"kind": "not_needed"})
        for session in ("alice", "session-b", ""):
            with self.subTest(session=session):
                environment = {**self.environment, "CLAUDE_CODE_SESSION_ID": session}
                self.assert_command(self.command("claim", "--pid", str(owner.pid), "--what", "tests",
                                                 environment=environment), 10, "blocked by alice: release work\n")
                self.assertFalse((self.state_directory / "run.json").exists())

    def test_a_memory_wait_reservation_cannot_transfer_after_another_session_blocks_the_mac(self) -> None:
        self.write_config(mac_enabled="on")
        waiter = self.start_child()
        runner = self.start_child()
        claimed = self.command("claim", "--pid", str(waiter.pid),
                               "--worktree", str(self.root), "--what", "mend sample")
        self.assert_command(claimed, 0, "claimed\n")
        before = self.run_state()
        _ = self.write_block(session="assembly-session", free_message={"kind": "not_needed"})
        self.assert_command(self.command("free-now", "--repo-root", str(self.root)), 1, "blocked\n")
        result = self.command("claim", "--pid", str(runner.pid), "--from-pid", str(waiter.pid),
                              "--claim-id", before["claim_id"], "--episode", before["episode"], "--attempt", before["attempt"],
                              "--worktree", str(self.root), "--remote", "test-mac", "--what", "mend sample")
        self.assert_command(result, 10, "blocked by alice: release work\n")
        self.assertEqual(self.run_state(), before)

    def test_free_now_reads_past_own_block_to_free_or_busy(self) -> None:
        self.write_config(mac_enabled="on")
        _ = self.write_block(session=fixture_runtime_id("session-a"), free_message={"kind": "not_needed"})
        environment = self.unit_environment(fixture_runtime_id("session-a"))
        self.assert_command(self.command("free-now", environment=environment), 0, "free\n")
        other = {**self.environment, "CLAUDE_CODE_SESSION_ID": "session-b"}
        self.assert_command(self.command("free-now", environment=other), 1, "blocked\n")
        owner = self.start_child()
        self.assert_command(self.command("claim", "--pid", str(owner.pid), "--what", "own tests",
                                         environment=environment), 0, "claimed\n")
        self.assert_command(self.command("free-now", environment=environment), 1, "busy\n")
        self.assertEqual(self.logged_arguments("gh"), [])

    def test_unit_block_records_director_session_and_keeps_ci_off(self) -> None:
        environment = self.unit_environment(fixture_runtime_id("session-a"))
        result = self.command("block", "--hours", "1", "--holder", "alice", "--for", "unit tests",
                              environment=environment)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.block_state()["session"], fixture_runtime_id("session-a"))
        self.assertEqual(self.read_fixture_variable(), "false")
        owner = self.start_child()
        self.assert_command(self.command("claim", "--pid", str(owner.pid), "--what", "unit tests",
                                         environment=environment), 0, "claimed\n")
        self.assertEqual(self.run_state().get("holder_session"), fixture_runtime_id("session-a"))

    def test_takeover_keeps_holder_session_and_starts_claim_watcher(self) -> None:
        previous = self.kept_claim()
        previous["holder_session"] = "original-holder"
        _ = (self.state_directory / "run.json").write_text(json.dumps(previous))
        self.clear_log("systemd-run")
        taker = self.start_child()
        environment = {**self.environment, "CLAUDE_CODE_SESSION_ID": "new-holder"}
        result = self.command("claim", "--pid", str(taker.pid), "--what", "new tests", "--remote", "new-mac",
                              environment=environment)
        self.assert_command(result, 13, "leftovers: previous-mac\n")
        self.assertEqual(self.run_state().get("holder_session"), "original-holder")
        self.assertEqual([arguments[-1] for arguments in self.logged_arguments("systemd-run")], ["watch-claim"])

    def test_refused_claims_start_no_claim_watcher(self) -> None:
        self.assertEqual(self.command("claim", "--pid", "-1", "--what", "invalid owner").returncode, 1)
        self.assertEqual(self.logged_arguments("systemd-run"), [])
        owner = self.start_child()
        self.claim(owner)
        self.clear_log("systemd-run")
        self.assertEqual(self.command("claim", "--pid", str(os.getpid()), "--what", "busy tests").returncode, 11)
        self.assertEqual(self.logged_arguments("systemd-run"), [])
        self.assert_command(self.release_claim(owner.pid), 0, "")
        _ = self.write_block(free_message={"kind": "not_needed"})
        self.assertEqual(self.command("claim", "--pid", str(owner.pid), "--what", "blocked tests").returncode, 10)
        self.assertEqual(self.logged_arguments("systemd-run"), [])
        _ = (self.state_directory / "run.json").write_text("{}")
        self.assertEqual(self.command("claim", "--pid", str(owner.pid), "--what", "unreadable tests").returncode, 12)
        self.assertEqual(self.logged_arguments("systemd-run"), [])

    def test_run_reader_accepts_old_record_and_decodes_idle_fields(self) -> None:
        self.state_directory.mkdir()
        record: RunState = {"claim_id": "fixture-claim", "episode": "fixture-episode",
                            "attempt": "fixture-attempt", "submitting_session": "", "pid": os.getpid(), "proc_start": "owner-start", "what": "tests",
                            "worktree": str(self.root), "since": "2026-10-13T12:00:00+00:00"}
        path = self.state_directory / "run.json"
        _ = path.write_text(json.dumps(record))
        self.assertEqual(mac_test.read_run(path), record)
        record.update(holder_session="holder", idle_since="2026-10-13T12:05:00+00:00")
        _ = path.write_text(json.dumps(record))
        self.assertEqual(mac_test.read_run(path), record)

    def test_status_adds_idle_since_for_process_and_remote_claims(self) -> None:
        owner = self.start_child()
        self.claim(owner)
        self.write_config(ci_repo="")
        record = self.run_state()
        record["idle_since"] = "2026-10-13T12:05:00+00:00"
        path = self.state_directory / "run.json"
        for remote in (False, True):
            with self.subTest(remote=remote):
                if remote:
                    record["remote_host"] = "previous-mac"
                    self.stop_child(owner)
                _ = path.write_text(json.dumps(record))
                result = self.command("status")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(", idle since 08:05", result.stdout.splitlines()[0])

    def test_process_claim_lapses_after_its_owner_ends(self) -> None:
        owner = self.start_child()
        self.claim(owner)
        self.assertNotIn("remote_host", self.run_state())
        self.stop_child(owner)
        self.write_config(ci_repo="")
        self.assert_command(self.command("status"), 0, "free\nno block\nCI's Mac switch: not configured\n")
        self.assertFalse((self.state_directory / "run.json").exists())

    def test_remote_takeover_preserves_job_fields_and_refuses_a_second_live_taker(self) -> None:
        previous = self.kept_claim()
        taker, other = self.start_child(), self.start_child()
        taken = self.command("claim", "--pid", str(taker.pid), "--what", "new tests",
                             "--worktree", str(self.root / "new"), "--remote", "new-mac",
                             environment={**self.environment, "CLAUDE_CODE_SESSION_ID": "cleanup-session"})
        self.assertEqual(taken.returncode, 13, taken.stdout + taken.stderr)
        self.assertEqual(taken.stdout + taken.stderr, "leftovers: previous-mac\n")
        after = self.run_state()
        self.assertEqual(after["pid"], taker.pid)
        self.assertEqual(process_identity.Started(after["proc_start"]), process_identity.process_start(taker.pid))
        owner_fields = ("pid", "proc_start", "submitting_session", "cleanup_pending",
                        "cleanup_previous_pid", "cleanup_previous_proc_start")
        self.assertEqual({key: value for key, value in after.items() if key not in owner_fields},
                         {key: value for key, value in previous.items() if key not in owner_fields})
        self.assertEqual((after.get("cleanup_previous_pid"), after.get("cleanup_previous_proc_start")),
                         (previous["pid"], previous["proc_start"]))
        self.assertEqual(after["submitting_session"], "cleanup-session")
        self.assertIs(after.get("cleanup_pending"), True)
        refused = self.command("claim", "--pid", str(other.pid), "--what", "third tests", "--remote", "third-mac")
        self.assertEqual(refused.returncode, 11, refused.stdout + refused.stderr)
        self.assertTrue(refused.stdout.startswith("busy: older tests since "), refused.stdout)
        self.assertEqual(self.run_state(), after)

    def test_only_the_live_taker_gives_a_taken_over_claim_back_to_its_ended_owner(self) -> None:
        previous = self.kept_claim()
        taker, other = self.start_child(), self.start_child()
        taken = self.command("claim", "--pid", str(taker.pid), "--what", "new tests",
                             "--worktree", str(self.root / "new"), "--remote", "new-mac")
        self.assertEqual(taken.returncode, 13, taken.stdout + taken.stderr)
        after = self.run_state()
        identity = ("--claim-id", previous["claim_id"], "--episode", previous["episode"],
                    "--attempt", previous["attempt"])
        refused = self.command("give-back", "--pid", str(other.pid), *identity)
        self.assertEqual(refused.returncode, 12, refused.stdout + refused.stderr)
        self.assertEqual(self.run_state(), after)
        self.assert_command(self.command("give-back", "--pid", str(taker.pid), *identity), 0, "given back\n")
        given = self.run_state()
        self.assertEqual((given["pid"], given["proc_start"]), (previous["pid"], previous["proc_start"]))
        self.assertIs(given.get("cleanup_pending"), True)
        self.assertNotIn("cleanup_previous_pid", given)
        self.assertNotIn("cleanup_previous_proc_start", given)
        repeated = self.command("give-back", "--pid", str(taker.pid), *identity)
        self.assertEqual(repeated.returncode, 12, repeated.stdout + repeated.stderr)
        self.assertEqual(self.run_state(), given)

    def test_process_claim_waits_for_kept_remote_claim_and_reports_leftovers(self) -> None:
        record = self.kept_claim()
        since = datetime.fromisoformat(record["since"]).astimezone(LOCAL_ZONE).strftime("%H:%M")
        self.assert_command(self.command("claim", "--pid", str(os.getpid()), "--what", "local tests", "--wait", "0.05"),
                            11, f"busy: leftovers of older tests on previous-mac since {since}\n")
        self.assertEqual(self.run_state(), record)

    def test_status_names_kept_claim_and_matching_release_ends_it(self) -> None:
        record = self.kept_claim()
        self.write_config(ci_repo="")
        status = self.command("status")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        self.assertIn(f"running: leftovers of older tests on previous-mac since {self.local_time(record['since'])}, "
                      + f"kept under pid {record['pid']}\n", status.stdout)
        self.assert_command(self.release_record(record, pid=os.getpid()), 0, "")
        self.assertEqual(self.run_state(), record)
        self.assert_command(self.release_claim(record["pid"]), 0, "")
        self.assertFalse((self.state_directory / "run.json").exists())

    def test_late_release_cannot_remove_a_new_attempt_for_the_same_process(self) -> None:
        owner = self.start_child()
        for scope in (self.root, self.repository("hana")):
            with self.subTest(scope=scope):
                arguments = ("claim", "--pid", str(owner.pid), "--what", "tests", "--worktree", str(scope),
                             "--episode", "episode", "--session", "submitting-session")
                self.assert_command(self.command(*arguments, "--claim-id", "claim-a", "--attempt", "attempt-a"),
                                    0, "claimed\n")
                previous = self.run_state() if scope == self.root else self.repository_claim("hana")
                self.assert_command(self.release_record(previous), 0, "")
                self.assert_command(self.command(*arguments, "--claim-id", "claim-b", "--attempt", "attempt-b"),
                                    0, "claimed\n")
                current = self.run_state() if scope == self.root else self.repository_claim("hana")
                self.assertEqual(current["submitting_session"], "submitting-session")
                for field in ("claim_id", "episode", "attempt"):
                    with self.subTest(mismatched=field):
                        stale = current.copy()
                        if field == "claim_id":
                            stale["claim_id"] = previous["claim_id"]
                        elif field == "episode":
                            stale["episode"] = "old-episode"
                        else:
                            stale["attempt"] = previous["attempt"]
                        self.assert_command(self.release_record(stale), 0, "")
                        remaining = self.run_state() if scope == self.root else self.repository_claim("hana")
                        self.assertEqual(remaining, current)
                self.assert_command(self.release_record(previous), 0, "")
                remaining = self.run_state() if scope == self.root else self.repository_claim("hana")
                self.assertEqual(remaining, current)
                self.assert_command(self.release_record(current), 0, "")
                self.assertEqual(self.claim_names(), [])
                self.assertFalse((self.state_directory / "run.json").exists())

    def test_pending_block_waits_for_kept_claim_and_takeover_precedes_block_refusal(self) -> None:
        record = self.kept_claim()
        block = self.command("block", "--hours", "1", "--holder", "alice", "--for", "render work")
        self.assertEqual(block.returncode, 0, block.stdout + block.stderr)
        self.assertIn("Block pending for alice: older tests is running on the Mac.", block.stdout)
        self.assertEqual(self.block_state()["state"], "pending")
        status = self.command("status")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        self.assertEqual(self.block_state()["state"], "pending")
        self.assertEqual(self.run_state(), record)
        taker = self.start_child()
        taken = self.command("claim", "--pid", str(taker.pid), "--what", "new tests", "--remote", "new-mac")
        self.assertEqual(taken.returncode, 13, taken.stdout + taken.stderr)
        self.assertEqual(taken.stdout + taken.stderr, "leftovers: previous-mac\n")
        self.assertEqual(self.block_state()["state"], "pending")
        self.assertEqual(self.run_state()["pid"], taker.pid)

    def test_run_record_without_remote_host_still_decodes_with_mapping_access(self) -> None:
        started = process_identity.process_start(os.getpid())
        self.assertIsInstance(started, process_identity.Started)
        assert isinstance(started, process_identity.Started)
        record: RunState = {"claim_id": "fixture-claim", "episode": "fixture-episode",
                            "attempt": "fixture-attempt", "submitting_session": "", "pid": os.getpid(), "proc_start": started.start, "what": "legacy tests",
                            "worktree": str(self.root), "since": datetime.now(timezone.utc).isoformat()}
        self.state_directory.mkdir()
        path = self.state_directory / "run.json"
        _ = path.write_text(json.dumps(record))
        before = path.read_bytes()
        decoded = mac_test.read_run(path)
        self.assertNotIsInstance(decoded, mac_test.NoRun)
        if not isinstance(decoded, mac_test.NoRun):
            self.assertTrue(mac_test.run_is_live(decoded))
            for key in ("pid", "proc_start", "what", "worktree", "since"):
                self.assertEqual(decoded[key], record[key])
        self.assertEqual(path.read_bytes(), before)

    def test_free_now_answers_from_local_state_alone(self) -> None:
        self.write_config(mac_enabled="off")
        self.assert_command(self.command("free-now"), 1, "off\n")
        self.write_config(mac_enabled="on")
        self.assert_command(self.command("free-now"), 0, "free\n")

        owner = self.start_child()
        self.assert_command(self.command("claim", "--pid", str(owner.pid), "--what", "alpha tests"), 0, "claimed\n")
        self.assert_command(self.command("free-now"), 1, "busy\n")
        self.assert_command(self.release_claim(owner.pid), 0, "")
        record = self.kept_claim()
        # The next claim takes a kept claim over, so the kept claim does not make the Mac busy.
        self.assert_command(self.command("free-now"), 0, "free\n")
        self.assert_command(self.release_claim(record["pid"]), 0, "")
        self.assert_command(self.command("free-now"), 0, "free\n")

        backoff = self.state_directory / "unreachable_until"
        _ = backoff.write_text(f"{time.time() + 300:.6f}\n", encoding="utf-8")
        self.assert_command(self.command("free-now"), 1, "backoff\n")
        _ = backoff.write_text(f"{time.time() - 1:.6f}\n", encoding="utf-8")
        self.assert_command(self.command("free-now"), 0, "free\n")

        _ = self.write_block(free_message={"kind": "not_needed"})
        self.assert_command(self.command("free-now"), 1, "blocked\n")
        _ = (self.state_directory / "block.json").write_text("damaged\n", encoding="utf-8")
        self.assert_command(self.command("free-now"), 1, "state\n")
        (self.state_directory / "block.json").unlink()

        settings = self.root / "other.conf"
        _ = write_config_fixture(settings, template="mac_test")
        self.assert_command(self.command("free-now", "--settings", str(settings)), 0, "free\n")
        self.assert_command(self.command("free-now"), 0, "free\n")
        self.assertEqual(self.logged_arguments("gh"), [])

    def test_claim_reports_damaged_block_state(self) -> None:
        self.state_directory.mkdir()
        block_path = self.state_directory / "block.json"
        _ = block_path.write_text("damaged\n", encoding="utf-8")

        result = self.command(
            "claim",
            "--pid",
            str(os.getpid()),
            "--what",
            "alpha tests",
            "--worktree",
            str(self.root / "alpha"),
        )

        self.assert_command(result, 12, f"state unreadable: {block_path}\n")
        self.assertFalse((self.state_directory / "run.json").exists())

    def repository(self, name: str) -> Path:
        """Create a Git repository without an origin."""
        directory = self.root / "repositories" / name
        _ = subprocess.run(["git", "init", "-q", str(directory)], env=self.environment, check=True)
        _ = subprocess.run(["git", "-C", str(directory), "-c", "user.name=Fixture",
                            "-c", "user.email=fixture@example.invalid", "-c", "core.hooksPath=/dev/null",
                            "commit", "-qm", "Fixture", "--no-gpg-sign", "--allow-empty"],
                           env=self.environment, check=True)
        return directory

    def repository_claim(self, name: str) -> RunState:
        path = self.state_directory / "claims" / self.repository_claim_name(name)
        return cast(RunState, json.loads(path.read_text(encoding="utf-8")))

    def repository_claim_name(self, name: str) -> str:
        identity = claim_state.mac_repository_identity(str(self.root / "repositories" / name))
        assert isinstance(identity, claim_state.MacMirrorIdentity)
        return identity.claim_file

    def claim_in(self, owner: int, what: str, worktree: Path) -> subprocess.CompletedProcess[str]:
        return self.command("claim", "--pid", str(owner), "--what", what, "--worktree", str(worktree))

    def busy_line(self, record: RunState) -> str:
        since = datetime.fromisoformat(record["since"]).astimezone(LOCAL_ZONE).strftime("%H:%M")
        return f"busy: {record['what']} since {since}\n"

    def claim_names(self) -> list[str]:
        claims = self.state_directory / "claims"
        return sorted(path.name for path in claims.iterdir()) if claims.exists() else []

    def test_two_repositories_claim_the_mac_at_once(self) -> None:
        hana, liner = self.repository("hana"), self.repository("cargo-liner")
        first, second = self.start_child(), self.start_child()
        self.assert_command(self.claim_in(first.pid, "hana tests", hana), 0, "claimed\n")
        self.assert_command(self.claim_in(second.pid, "liner tests", liner), 0, "claimed\n")
        self.assertEqual(self.claim_names(), sorted(self.repository_claim_name(name) for name in ("cargo-liner", "hana")))
        self.assertFalse((self.state_directory / "run.json").exists())
        self.assertEqual((self.repository_claim("hana")["pid"], self.repository_claim("hana")["worktree"]),
                         (first.pid, str(hana)))
        self.assertEqual((self.repository_claim("cargo-liner")["pid"], self.repository_claim("cargo-liner")["worktree"]),
                         (second.pid, str(liner)))
        self.write_config(ci_repo="")
        status = self.command("status")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        lines = status.stdout.splitlines()
        self.assertEqual(lines[0], f"running: hana tests ({hana}) since {self.local_time(self.repository_claim('hana')['since'])}")
        self.assertEqual(lines[1], f"running: liner tests ({liner}) since "
                         + self.local_time(self.repository_claim("cargo-liner")["since"]))
        self.assertEqual(lines[2:], ["no block", "CI's Mac switch: not configured"])

    def test_only_an_assigned_mac_claim_reaches_launch_permission_with_the_switch_off(self) -> None:
        from scripts.build_hold.owning_session import NoOwningSession
        from scripts.build_queue import admission_protocol as wire, placement

        worktree = self.repository("hana")
        mirror = claim_state.mac_repository_identity(str(worktree))
        assert isinstance(mirror, claim_state.ResolvedMacMirror)
        repository = mirror.claim_repository()
        assert isinstance(repository, claim_state.MacRepositoryIdentity)
        owner = self.start_child()
        started = process_identity.process_start(owner.pid)
        assert isinstance(started, process_identity.Started)
        scope = claim_state.RepositoryScope(mirror.mirror_name, mirror.key)
        assignment = placement.PlacementAssignment("episode", "attempt", placement.PlacementDestination(
            "mac", "mac", "fixture-mac", scope), execution_identity.SourceKeyKnown("source"),
            placement.SubmittingOwner("fixture", owner.pid, started.start), NoOwningSession(), time.time())
        self.write_config(mac_enabled="off")

        self.assert_command(self.claim_in(owner.pid, "hana tests", worktree), 12, "The mac lane is off\n")
        self.assertEqual(self.claim_names(), [])
        result = self.command("claim", "--pid", str(owner.pid), "--what", "hana tests", "--worktree", str(worktree),
            "--mac-repository", json.dumps(repository.record()), "--assignment", wire.encode_reply(wire.Assignment(assignment)))
        self.assert_command(result, 0, "claimed\n")
        self.assertEqual(self.repository_claim("hana")["attempt"], assignment.attempt)

    def test_second_claim_for_one_repository_is_busy(self) -> None:
        hana = self.repository("hana")
        (hana / "crates").mkdir()
        first, second = self.start_child(), self.start_child()
        self.assert_command(self.claim_in(first.pid, "hana tests", hana), 0, "claimed\n")
        held = self.repository_claim("hana")
        self.assert_command(self.claim_in(second.pid, "more hana tests", hana / "crates"), 11, self.busy_line(held))
        self.assertEqual(self.repository_claim("hana"), held)
        self.assertEqual(self.claim_names(), [self.repository_claim_name("hana")])
        self.assert_command(self.release_record(held), 0, "")
        competitors = [self.start_command(
            "claim", "--pid", str(owner.pid), "--what", f"episode-{index} tests", "--worktree", str(hana),
            "--claim-id", f"claim-{index}", "--episode", f"episode-{index}", "--attempt", "attempt-1")
            for index, owner in enumerate((first, second))]
        answers = [process.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS) for process in competitors]
        self.assertEqual(sorted(process.returncode for process in competitors), [0, 11], answers)
        winner = self.repository_claim("hana")
        self.assertEqual(winner["episode"], f"episode-{0 if competitors[0].returncode == 0 else 1}")
        self.assertEqual(self.claim_names(), [self.repository_claim_name("hana")])

    def test_dead_repository_claim_frees_itself(self) -> None:
        hana = self.repository("hana")
        owner = self.start_child()
        self.assert_command(self.claim_in(owner.pid, "hana tests", hana), 0, "claimed\n")
        self.stop_child(owner)
        taker = self.start_child()
        self.assert_command(self.claim_in(taker.pid, "new hana tests", hana), 0, "claimed\n")
        after = self.repository_claim("hana")
        self.assertEqual((after["pid"], after["what"]), (taker.pid, "new hana tests"))

    def test_block_declines_every_repository_and_whole_mac_claim(self) -> None:
        hana, liner = self.repository("hana"), self.repository("cargo-liner")
        _ = self.write_block(free_message={"kind": "not_needed"})
        owner = self.start_child()
        for worktree in (hana, liner, self.root / "elsewhere"):
            with self.subTest(worktree=worktree.name):
                self.assert_command(self.claim_in(owner.pid, "tests", worktree), 10, "blocked by alice: release work\n")
        self.assertEqual(self.claim_names(), [])
        self.assertFalse((self.state_directory / "run.json").exists())

    def test_free_now_answers_for_the_named_repository(self) -> None:
        hana, liner = self.repository("hana"), self.repository("cargo-liner")
        (hana / "crates").mkdir()
        self.write_config(mac_enabled="on")
        path = self.state_directory / "mirror-busy-hana.until"
        path.parent.mkdir(parents=True, exist_ok=True)
        for value, answer in ((str(time.time() + 120), "busy"), (str(time.time() - 1), "free"),
                              ("nan", "free"), ("invalid", "free")):
            with self.subTest(backoff=value):
                _ = path.write_text(value)
                self.assert_command(self.command("free-now", "--repo-root", str(hana)),
                                    1 if answer == "busy" else 0, answer + "\n")
                self.assert_command(self.command("free-now", "--repo-root", str(liner)), 0, "free\n")
        path.unlink()
        self.assertEqual(self.logged_arguments("ssh"), [])
        owner = self.start_child()
        self.assert_command(self.claim_in(owner.pid, "hana tests", hana), 0, "claimed\n")
        self.assert_command(self.command("free-now", "--repo-root", str(liner)), 0, "free\n")
        self.assert_command(self.command("free-now", "--repo-root", str(hana)), 1, "busy\n")
        self.assert_command(self.command("free-now", "--repo-root", str(hana / "crates")), 1, "busy\n")
        self.assert_command(self.command("free-now"), 1, "busy\n")
        _ = self.write_block(free_message={"kind": "not_needed"})
        self.assert_command(self.command("free-now", "--repo-root", str(liner)), 1, "blocked\n")
        self.assertEqual(self.logged_arguments("gh"), [])

    def start_script_child(self, code: str) -> subprocess.Popen[str]:
        ready = self.root / f"ready-{len(self.children)}"
        child = subprocess.Popen([sys.executable, "-c", code + f"\nopen({str(ready)!r}, 'w').close()\n"
                                  + f"import time\ntime.sleep({test_hang_guard.TEST_HANG_GUARD_SECS})"], text=True)
        self.children.append(child)
        self.wait_for_path(ready)
        return child

    def copy_claim(self, owner: int, worktree: Path) -> subprocess.CompletedProcess[str]:
        return self.command("claim", "--pid", str(owner), "--what", "nextest hana", "--worktree", str(worktree),
                            "--copy")

    def test_copy_claim_record_status_and_free_now(self) -> None:
        hana = self.repository("hana")
        self.write_config(mac_enabled="on", ci_repo="")
        owner = self.start_child()
        self.assert_command(self.copy_claim(owner.pid, hana), 0, "claimed\n")
        record = self.repository_claim("hana")
        self.assertIs(record.get("copy"), True)
        status = self.command("status")
        self.assertEqual(status.stdout.splitlines()[0], f"running: copy of nextest hana ({hana}) since "
                         + self.local_time(record["since"]))
        self.assert_command(self.command("free-now", "--repo-root", str(hana)), 1, "busy\n")
        self.assert_command(self.command("free-now", "--repo-root", str(hana), "--copy"), 1, "busy\n")
        self.assert_command(self.release_claim(owner.pid), 0, "")
        self.assert_command(self.claim_in(owner.pid, "hana tests", hana), 0, "claimed\n")
        self.assertNotIn("copy", self.repository_claim("hana"))
        self.assert_command(self.command("free-now", "--repo-root", str(hana)), 1, "busy\n")
        self.assert_command(self.command("free-now", "--repo-root", str(hana), "--copy"), 1, "busy\n")

    def test_new_test_stops_a_copy_and_claims(self) -> None:
        hana = self.repository("hana")
        copy = self.start_child()
        self.assert_command(self.copy_claim(copy.pid, hana), 0, "claimed\n")
        taker = self.start_child()
        # The copy's parent reaps it, as the copy watcher reaps offload.py.
        reaper = threading.Thread(target=copy.wait)
        reaper.start()
        self.assert_command(self.claim_in(taker.pid, "hana tests", hana), 0, "claimed\n")
        reaper.join(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertEqual(copy.returncode, -15)
        self.assertEqual(self.repository_claim("hana")["pid"], taker.pid)

    def test_copy_that_does_not_stop_leaves_the_new_test_busy(self) -> None:
        hana = self.repository("hana")
        copy = self.start_script_child("import signal\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)")
        try:
            self.assert_command(self.copy_claim(copy.pid, hana), 0, "claimed\n")
            held = self.repository_claim("hana")
            taker = self.start_child()
            started = time.monotonic()
            result = self.command("claim", "--pid", str(taker.pid), "--what", "hana tests", "--worktree", str(hana),
                                  environment={**self.environment, "MAC_TEST_COPY_YIELD_S": "0.5"})
            self.assert_command(result, 11, self.busy_line(held))
            self.assertGreaterEqual(time.monotonic() - started, 0.5)
            self.assertIsNone(copy.poll())
            self.assertEqual(self.repository_claim("hana"), held)
        finally:
            copy.kill()

    def test_a_copy_never_replaces_a_copy_and_a_mac_only_run_never_gives_way(self) -> None:
        hana = self.repository("hana")
        first, second = self.start_child(), self.start_child()
        self.assert_command(self.copy_claim(first.pid, hana), 0, "claimed\n")
        held = self.repository_claim("hana")
        self.assert_command(self.copy_claim(second.pid, hana), 11, self.busy_line(held))
        self.assertIsNone(first.poll())
        self.assert_command(self.release_claim(first.pid), 0, "")
        self.assert_command(self.claim_in(first.pid, "hana tests", hana), 0, "claimed\n")
        held = self.repository_claim("hana")
        self.assert_command(self.claim_in(second.pid, "more hana tests", hana), 11, self.busy_line(held))
        self.assert_command(self.copy_claim(second.pid, hana), 11, self.busy_line(held))
        self.assertIsNone(first.poll())

    def write_machine_wide_record(self, owner: int, worktree: Path) -> RunState:
        started = process_identity.process_start(owner)
        assert isinstance(started, process_identity.Started)
        record: RunState = {"claim_id": "fixture-claim", "episode": "fixture-episode",
                            "attempt": "fixture-attempt", "submitting_session": "", "pid": owner, "proc_start": started.start, "what": "older tests",
                            "worktree": str(worktree), "since": datetime.now(timezone.utc).isoformat()}
        self.state_directory.mkdir(exist_ok=True)
        _ = (self.state_directory / "run.json").write_text(json.dumps(record), encoding="utf-8")
        return record

    def test_read_claims_keeps_whole_mac_scope_for_relative_legacy_worktree(self) -> None:
        record = self.write_machine_wide_record(os.getpid(), Path("repositories/hana"))
        paths = mac_test.StatePaths(self.state_directory)

        claim, = mac_test.read_claims(paths)

        self.assertEqual((claim.scope, claim.path, claim.record), (mac_test.WHOLE_MAC, paths.run, record))

    def test_relative_legacy_cleanup_cannot_resume_from_a_reservation(self) -> None:
        from scripts.build_hold.owning_session import NoOwningSession
        from scripts.build_targets import build_targets

        worktree = self.repository("hana")
        owner = self.start_child()
        record = self.write_machine_wide_record(owner.pid, Path("repositories/hana"))
        paths = mac_test.StatePaths(self.state_directory)
        record.update(remote_host="previous-mac", cleanup_pending=True)
        _ = paths.run.write_text(json.dumps(record), encoding="utf-8")
        before = paths.run.read_bytes()
        identity = claim_state.ClaimIdentity(record["claim_id"], record["episode"], record["attempt"])
        with mock.patch.dict(os.environ, self.environment):
            self.assertEqual(build_targets.wait_claim_identity(paths, str(worktree), owner.pid,
                session=NoOwningSession(), expected=identity), claim_state.NO_CLAIM_IDENTITY)
        result = self.command("claim", "--what", "hana tests", "--pid", str(os.getpid()), "--from-pid", str(owner.pid),
                              "--worktree", str(worktree), "--remote", "fixture-mac", "--claim-id",
                              identity.claim_id, "--episode", identity.episode, "--attempt", identity.attempt)
        self.assertEqual(result.returncode, 12, result.stdout + result.stderr)
        self.assertIn("cannot adopt the Mac claim: scope", result.stderr)
        self.assertEqual(paths.run.read_bytes(), before)

    def test_machine_wide_record_holds_every_repository_with_a_known_worktree(self) -> None:
        hana, liner = self.repository("hana"), self.repository("cargo-liner")
        self.write_config(mac_enabled="on")
        owner, other = self.start_child(), self.start_child()
        record = self.write_machine_wide_record(owner.pid, hana)
        legacy = self.state_directory / "run.json"
        before = legacy.read_bytes()
        self.assert_command(self.claim_in(other.pid, "hana tests", hana), 11, self.busy_line(record))
        self.assert_command(self.command("free-now", "--repo-root", str(hana)), 1, "busy\n")
        self.assert_command(self.command("free-now", "--repo-root", str(liner)), 1, "busy\n")
        self.assert_command(self.claim_in(other.pid, "liner tests", liner), 11, self.busy_line(record))
        self.assertEqual(legacy.read_bytes(), before)
        self.assert_command(self.release_claim(owner.pid), 0, "")
        self.assertFalse(legacy.exists())
        self.assert_command(self.claim_in(other.pid, "liner tests", liner), 0, "claimed\n")
        self.assertEqual(self.claim_names(), [self.repository_claim_name("cargo-liner")])
        self.assert_command(self.claim_in(owner.pid, "hana tests", hana), 0, "claimed\n")

    def test_machine_wide_record_outside_any_repository_holds_every_repository(self) -> None:
        hana, liner = self.repository("hana"), self.repository("cargo-liner")
        self.write_config(mac_enabled="on")
        owner, other = self.start_child(), self.start_child()
        record = self.write_machine_wide_record(owner.pid, self.root / "elsewhere")
        legacy = self.state_directory / "run.json"
        before = legacy.read_bytes()
        for worktree in (hana, liner):
            with self.subTest(worktree=worktree.name):
                self.assert_command(self.claim_in(other.pid, "tests", worktree), 11, self.busy_line(record))
                self.assert_command(self.command("free-now", "--repo-root", str(worktree)), 1, "busy\n")
        self.assertEqual(legacy.read_bytes(), before)
        self.assertEqual(self.claim_names(), [])
        self.assert_command(self.release_claim(owner.pid), 0, "")
        self.assertFalse(legacy.exists())

    def test_whole_mac_claim_waits_for_any_repository_claim(self) -> None:
        hana, liner = self.repository("hana"), self.repository("cargo-liner")
        owner, other = self.start_child(), self.start_child()
        self.assert_command(self.claim_in(owner.pid, "hana tests", hana), 0, "claimed\n")
        held = self.repository_claim("hana")
        self.assert_command(self.command("claim", "--pid", str(other.pid), "--what", "mac tests"), 11, self.busy_line(held))
        self.assertFalse((self.state_directory / "run.json").exists())
        self.assert_command(self.release_claim(owner.pid), 0, "")
        self.assert_command(self.command("claim", "--pid", str(other.pid), "--what", "mac tests"), 0, "claimed\n")
        whole = self.run_state()
        self.assertEqual(whole["worktree"], str(self.root))
        self.assert_command(self.claim_in(owner.pid, "liner tests", liner), 11, self.busy_line(whole))

    def test_release_removes_the_owner_claims_past_a_damaged_claim_file(self) -> None:
        hana = self.repository("hana")
        owner = self.start_child()
        self.assert_command(self.claim_in(owner.pid, "hana tests", hana), 0, "claimed\n")
        damaged = self.state_directory / "claims" / "cargo-liner.json"
        _ = damaged.write_text("damaged\n", encoding="utf-8")
        self.assert_command(self.release_claim(owner.pid), 0, "")
        self.assertEqual(self.claim_names(), ["cargo-liner.json"])
        self.assert_command(self.claim_in(owner.pid, "hana tests", hana), 12, f"state unreadable: {damaged}\n")

    def hold_events(self, expected: int = 1) -> list[HoldEventRecord]:
        deadline = time.monotonic() + test_hang_guard.TEST_HANG_GUARD_SECS
        while True:
            rows = [cast(HoldEventRecord, json.loads(line))
                    for path in (self.root / "buildlog").rglob("*.jsonl")
                    for line in path.read_text().splitlines()]
            if len(rows) >= expected or time.monotonic() >= deadline:
                return sorted(rows, key=lambda row: (row["at"], row["event"] != "began"))
            time.sleep(0.01)

    def test_locked_log_does_not_delay_block_or_keep_coordination_locks(self) -> None:
        self.write_config(ci_repo="")
        log = self.root / "buildlog" / socket.gethostname().split(".")[0] / f"{datetime.now(timezone.utc):%Y-%m}.jsonl"
        log.parent.mkdir(parents=True)
        with log.open("a+") as held_log:
            fcntl.flock(held_log, fcntl.LOCK_EX)
            try:
                result = self.command("block", "--hours", "1", "--holder", "alice", "--for", "rendering")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                block = self.block_state()
                for name in ("state.lock", "control.lock"):
                    with (self.state_directory / name).open("a+") as coordination:
                        fcntl.flock(coordination, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(coordination, fcntl.LOCK_UN)
                self.assertEqual(log.read_text(), "")
            finally:
                fcntl.flock(held_log, fcntl.LOCK_UN)
        self.assertEqual([(row["event"], row["hold_key"]) for row in self.hold_events()],
                         [("began", block["since"])])

    def test_cleanup_waits_for_detached_recorder_to_finish_writing(self) -> None:
        self.write_config(ci_repo="")
        log = self.root / "buildlog" / socket.gethostname().split(".")[0] / f"{datetime.now(timezone.utc):%Y-%m}.jsonl"
        log.parent.mkdir(parents=True)
        waiting = threading.Event()
        finished = threading.Event()
        errors: list[BaseException] = []

        def wait_for_writer() -> None:
            try:
                self.wait_for_fixture_writers()
            except BaseException as error:
                errors.append(error)
            finally:
                finished.set()

        real_select = select.select

        def observe_wait(readers: list[int], writers: list[int], exceptions: list[int],
                         timeout: float) -> tuple[list[int], list[int], list[int]]:
            # The writer pipe is still open while its recorder is held by flock.
            self.assertEqual(real_select(readers, writers, exceptions, 0)[0], [])
            waiting.set()
            return real_select(readers, writers, exceptions, timeout)

        with log.open("a+") as held_log, mock.patch.object(select, "select", side_effect=observe_wait):
            fcntl.flock(held_log, fcntl.LOCK_EX)
            result = self.command("block", "--hours", "1", "--holder", "alice", "--for", "rendering")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            waiter = threading.Thread(target=wait_for_writer)
            waiter.start()
            try:
                self.assertTrue(waiting.wait(test_hang_guard.TEST_HANG_GUARD_SECS))
                self.assertFalse(finished.is_set())
                self.assertEqual(log.read_text(), "")
            finally:
                fcntl.flock(held_log, fcntl.LOCK_UN)
                waiter.join(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertFalse(waiter.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(finished.is_set())
        self.assertEqual(len(self.hold_events()), 1)

    def test_recorder_waits_for_both_locks_to_close_and_reaps_finished_child(self) -> None:
        _ = self.write_block(free_message={"kind": "not_needed"})
        paths = mac_test.StatePaths(self.state_directory)
        block = mac_test.read_claim_block(paths)
        assert not isinstance(block, mac_test.NoMacBlock)
        launched: list[subprocess.Popen[bytes]] = []
        real_popen = subprocess.Popen

        def launch(command: list[str], *, stdin: int, stdout: int, stderr: int,
                   start_new_session: bool, close_fds: bool) -> subprocess.Popen[bytes]:
            for path in (paths.lock, paths.control_lock):
                with path.open("a+") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(lock, fcntl.LOCK_UN)
            self.assertTrue(start_new_session)
            self.assertTrue(close_fds)
            process = real_popen(command, stdin=stdin, stdout=stdout, stderr=stderr,
                                 start_new_session=start_new_session, close_fds=close_fds,
                                 pass_fds=(self.writer_write_fd,))
            launched.append(process)
            return process

        with mock.patch.dict(os.environ, self.environment), mock.patch.object(subprocess, "Popen", side_effect=launch):
            with mac_test.locked(paths.control_lock):
                with mac_test.locked(paths.lock):
                    mac_test.record_hold_event("began", block, datetime.now(timezone.utc))
                    self.assertEqual(launched, [])
                self.assertEqual(launched, [])
            for thread in threading.enumerate():
                if thread.name == "hold-event-recorder":
                    thread.join(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                    self.assertFalse(thread.is_alive())
        self.assertEqual(len(launched), 1)
        self.assertEqual(launched[0].returncode, 0)
        with self.assertRaises(ChildProcessError):
            _ = os.waitpid(launched[0].pid, os.WNOHANG)
        self.assertEqual(len(self.hold_events()), 1)

    def test_blocks_within_one_second_have_distinct_since_keys_and_ordered_events(self) -> None:
        self.write_config(ci_repo="")
        source = TERMINAL_CHILD + """
from datetime import datetime, timedelta, timezone
from scripts.mac_test import mac_test

class Clock(datetime):
    tick: int = 0

    @classmethod
    def now(cls, tz: object = None) -> datetime:
        cls.tick += 1
        return datetime(2026, 10, 13, 12, tzinfo=timezone.utc) + timedelta(microseconds=cls.tick)

mac_test.datetime = Clock
for arguments in (
    ["block", "--hours", "1", "--holder", "alice", "--for", "first block"],
    ["unblock", "--holder", "alice"],
    ["block", "--hours", "1", "--holder", "alice", "--for", "second block"],
):
    sys.argv = ["mac_test.py", *arguments]
    assert mac_test.main() == 0
"""
        result = subprocess.run([str(SCRIPT.parents[2] / "scripts/lib/py"), "-c", source, str(SCRIPT)],
                                env=self.environment, capture_output=True, text=True, timeout=test_hang_guard.TEST_HANG_GUARD_SECS, check=False,
                                pass_fds=(self.writer_write_fd,))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rows = self.hold_events(3)
        self.assertEqual([row["event"] for row in rows], ["began", "ended", "began"])
        self.assertEqual(rows[0]["hold_key"], rows[1]["hold_key"])
        self.assertNotEqual(rows[0]["hold_key"], rows[2]["hold_key"])
        self.assertEqual(rows[2]["hold_key"], self.block_state()["since"])
        self.assertLess(rows[1]["at"], rows[2]["at"])
        self.assertEqual(rows[0]["at"][:19], rows[2]["at"][:19])

    def test_repeated_block_records_one_begin_and_unblock_records_one_end_with_since_key(self) -> None:
        first = self.command("block", "--hours", "1", "--holder", "alice", "--for", "rendering")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        initial = self.block_state()
        self.save_old_block_words(initial)
        renewed = self.command("block", "--holder", "alice", "--for", "more rendering", "--hours", "2")
        self.assertEqual(renewed.returncode, 0, renewed.stdout + renewed.stderr)
        self.assertEqual(len(self.hold_events()), 1)
        self.assertEqual(self.block_state()["since"], initial["since"])
        self.assertEqual(self.block_state()["for"], "more rendering")
        self.assertNotIn("words", self.block_state())
        result = self.command("unblock", "--holder", "alice")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rows = self.hold_events(2)
        self.assertEqual([(row["event"], row["target"], row["hold_key"]) for row in rows],
                         [("began", "mac", initial["since"]), ("ended", "mac", initial["since"])])
        self.assertEqual(rows[0]["reason"], "rendering")
        self.assertEqual(rows[0]["until"], initial["expires"])
        self.assertEqual(rows[1]["reason"], "more rendering")
        self.assertFalse((self.state_directory / "block.json").exists())
        self.assertTrue(all(datetime.fromisoformat(row["at"].replace("Z", "+00:00")).utcoffset() == timedelta(0)
                            for row in rows))
        _ = self.command("unblock", "--holder", "alice")
        self.assertEqual(len(self.hold_events(2)), 2)

        with isolated_staff_file(self.root / "staff.json", self.environment):
            _ = fixture_list_producer()
            member = fixture_member("producer", name="before-rename")
            result = self.command("block", "--hours", "1", "--holder", member.id, "--for", "staff hold")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.block_state()["holder"], member.id)
            member = staff.rename(member.id, "after-rename")
            status = self.command("status")
            self.assertIn("blocked by after-rename since ", status.stdout)
            self.assertNotIn(member.id, status.stdout)
            self.assertEqual(mac_test.delivery_target(mac_test.HolderQueue(member.id)), member.id)
            self.assertEqual(mac_test.delivery_target(mac_test.RecordedSession("old-conversation", member.id)), member.id)
            staff_path = self.root / "staff.json"
            saved_staff = staff_path.read_bytes()
            try:
                _ = staff_path.write_text("{broken")
                status = self.command("status")
                self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
                self.assertIn(f"blocked by {member.id} since ", status.stdout)
            finally:
                _ = staff_path.write_bytes(saved_staff)
            result = self.command("unblock", "--holder", member.id)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse((self.state_directory / "block.json").exists())

    def test_block_rechecks_queue_state_at_publication(self) -> None:
        from scripts.build_hold.owning_session import NoOwningSession
        from scripts.build_queue import admission_records, admission_state, admission_wire, placement
        from scripts.buildlog import store

        self.write_config(ci_repo="")
        path = self.root / "buildlog/admission/state.json"
        path.parent.mkdir(parents=True)
        owner = self.start_child()
        start = process_identity.process_start(owner.pid)
        assert isinstance(start, process_identity.Started)
        assignment = placement.PlacementAssignment("episode", "attempt", placement.PlacementDestination(
            "mac", "mac", "fixture-mac", claim_state.WholeMacScope()), execution_identity.SourceKeyKnown("source"),
            placement.SubmittingOwner(store.host_name(), owner.pid, start.start), NoOwningSession(), time.time())
        write = mac_test.write_block

        for stage in ("first read", "second read", "launch"):
            with self.subTest(stage=stage):
                state = admission_state.ServiceState({}, {}, {}, admission_records.ReadyToStart())
                state.assignments["step"] = admission_records.SavedPlacementAssignment(assignment)
                _ = path.write_text("[]" if stage == "first read" else admission_wire.encode_record(state))

                def publish(destination: Path, block: mac_test.PendingMacBlock | mac_test.ActiveMacBlock) -> None:
                    if stage == "launch":
                        state.assignments["step"] = admission_records.SavedPlacementAssignment(
                            assignment, permission=placement.PermissionConsumed(time.time()))
                        _ = path.write_text(admission_wire.encode_record(state))
                    else:
                        _ = path.write_text("null")
                    write(destination, block)

                with mock.patch.object(mac_test, "write_block", publish):
                    result = self.command("block", "--hours", "1", "--holder", "alice", "--for", "rendering")
                if stage == "launch":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("waits for 1 run that already started", result.stdout)
                    self.assertEqual(len(self.hold_events()), 1)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stderr.splitlines(), [f"state unreadable: cannot read the queue state at {path}"])
                    self.assertIsInstance(mac_test.read_block(self.state_directory / "block.json"), mac_test.NoMacBlock)
                    self.assertEqual(self.hold_events(0), [])

    def test_pending_block_records_begin_before_it_becomes_active(self) -> None:
        from scripts.build_queue import target_availability
        from scripts.build_targets import target_config, targets
        from scripts.buildlog import holds

        owner = self.start_child()
        result = self.command("claim", "--pid", str(owner.pid), "--what", "local tests", "--worktree", str(self.root))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        blocked = self.command("block", "--hours", "1", "--holder", "alice", "--for", "rendering")
        self.assertEqual(blocked.returncode, 0, blocked.stdout + blocked.stderr)
        block = self.block_state()
        self.assertEqual(block["state"], "pending")
        self.assertEqual([(row["event"], row["hold_key"]) for row in self.hold_events()], [("began", block["since"])])
        self.assert_command(self.release_claim(owner.pid), 0, "")
        self.assertIn("waits for 1 run that already started", self.command("status").stdout)
        waiting = "waits for 1 run that already started"
        self.assertIn(waiting, self.command("status", "--target", "mac").stdout)
        renewed = self.command("block", "--holder", "alice", "--for", "rendering", "--hours", "2")
        self.assertEqual(renewed.returncode, 0, renewed.stderr)
        self.assertEqual(self.block_state()["keep"], block["keep"])
        block = self.block_state()
        self.save_old_block_words(block)
        with mock.patch.dict(os.environ, self.environment):
            self.assertIn(waiting, " ".join(holds.now_lines(holds.read_current_holds())))
            snapshot = targets.ssh_target_snapshot(target_config.configured_ssh_target("mac"))
            rows = target_availability.availability_rows((snapshot,), {}, LOCAL_ZONE)
            self.assertIn(waiting, rows[0]["reason"])
        other = self.start_child()
        self.assert_command(self.command("claim", "--pid", str(other.pid), "--what", "other tests"),
                            10, "blocked by alice: rendering\n")
        self.claim(owner, "next step")
        self.assert_command(self.release_claim(owner.pid), 0, "")
        self.assertEqual(self.logged_arguments("send-delivered"), [])
        self.stop_child(owner)
        watcher = self.start_command("watch")
        _ = self.wait_for_free_message({"kind": "sent"})
        status = self.command("status")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        self.assertIn(f'nate: "{fixture_hold_words().quote}" (2026-10-01 11:30 EDT)', status.stdout)
        self.assertEqual(self.block_state()["state"], "active")
        self.assertEqual(self.block_state()["words"], block["words"])
        self.assertEqual(len(self.hold_events()), 1)
        _ = self.command("unblock", "--holder", "alice")
        stdout, stderr = watcher.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertEqual(watcher.returncode, 0, stdout + stderr)
        self.assertEqual(len(self.logged_arguments("send-delivered")), 1)

    def test_pending_block_with_only_own_claim_activates_without_free_message(self) -> None:
        self.write_config(ci_repo="")
        owner = self.start_child()
        environment = {**self.environment, "CLAUDE_CODE_SESSION_ID": "session-a"}
        self.assert_command(self.command("claim", "--pid", str(owner.pid), "--what", "own tests",
                                         environment=environment), 0, "claimed\n")
        _ = self.write_block(session="session-a", state="pending",
                             waiting_on={"kind": "local_run", "what": "own tests"})

        result = self.command("status")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.block_state()["state"], "active")
        self.assertEqual(self.block_state()["free_message"], {"kind": "not_needed"})
        self.assertEqual(self.run_state().get("holder_session"), "session-a")
        self.assertEqual(self.logged_arguments("send"), [])
        self.assertEqual(self.logged_arguments("send-delivered"), [])

    def test_pending_block_waits_on_other_or_unrecorded_claim_beside_own_claim(self) -> None:
        own_repository = self.repository("hana")
        other_repository = self.repository("cargo-liner")
        owner = self.start_child()
        other = self.start_child()
        environment = {**self.environment, "CLAUDE_CODE_SESSION_ID": "session-a"}
        self.assert_command(self.command("claim", "--pid", str(owner.pid), "--what", "own tests",
                                         "--worktree", str(own_repository), environment=environment),
                            0, "claimed\n")
        for session in ("session-b", ""):
            with self.subTest(session=session):
                (self.state_directory / "block.json").unlink(missing_ok=True)
                other_environment = {**self.environment, "CLAUDE_CODE_SESSION_ID": session}
                self.assert_command(self.command("claim", "--pid", str(other.pid), "--what", "other tests",
                                                 "--worktree", str(other_repository), environment=other_environment),
                                    0, "claimed\n")
                _ = self.write_block(session="session-a", state="pending",
                                     waiting_on={"kind": "local_run", "what": "own tests"})

                result = self.command("status")

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.block_state()["state"], "pending")
                self.assertEqual(self.block_state()["waiting_on"], {"kind": "local_run", "what": "other tests"})
                self.assert_command(self.release_claim(other.pid), 0, "")
        self.assertEqual(self.logged_arguments("send-delivered"), [])

        (self.state_directory / "block.json").unlink()
        self.assert_command(self.command("claim", "--pid", str(other.pid), "--what", "other tests",
                                         "--worktree", str(other_repository)), 0, "claimed\n")
        blocked = self.command("block", "--hours", "1", "--holder", "alice", "--for", "rendering", environment=environment)
        self.assertEqual(blocked.returncode, 0, blocked.stderr)
        self.assert_command(self.release_claim(other.pid), 0, "")
        self.stop_child(other)
        for _ in range(2):
            self.assertEqual(self.command("status").returncode, 0)
        self.assertEqual(self.block_state()["state"], "active")
        self.assertEqual(len(self.logged_arguments("send-delivered")), 1)

    def test_block_placed_during_own_claim_is_active_without_free_message(self) -> None:
        owner = self.start_child()
        environment = {**self.environment, "CLAUDE_CODE_SESSION_ID": "session-a"}
        self.assert_command(self.command("claim", "--pid", str(owner.pid), "--what", "own tests",
                                         environment=environment), 0, "claimed\n")

        result = self.command("block", "--hours", "1", "--holder", "alice", "--for", "own work", environment=environment)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.block_state()["state"], "active")
        self.assertEqual(self.block_state()["free_message"], {"kind": "not_needed"})
        self.assertEqual(self.run_state().get("holder_session"), "session-a")
        self.assertEqual(self.read_fixture_variable(), "false")
        self.assertEqual(self.logged_arguments("send-delivered"), [])

    def test_block_records_state_and_turns_the_switch_off(self) -> None:
        environment = {**self.environment, "CLAUDE_CODE_SESSION_ID": "session-123"}
        result = self.command(
            "block", "--hours", "1",
            "--holder",
            "alice",
            "--for",
            "rendering",
            "--showrunner",
            "showrunner-one",
            environment=environment,
        )
        block = self.block_state()
        self.assert_command(
            result,
            0,
            "Mac blocked for alice: nothing is running there, it is free now.\n"
            + self.expiry_line(block),
        )
        self.assertEqual(
            set(block),
            {
                "version",
                "holder",
                "for",
                "since",
                "expires",
                "session",
                "showrunner",
                "state",
                "free_message",
                "ci",
            },
        )
        self.assertEqual(block["version"], 2)
        self.assertEqual(block["session"], "session-123")
        self.assertEqual(block["showrunner"], "showrunner-one")
        self.assertEqual(block["state"], "active")
        self.assertEqual(block["free_message"], {"kind": "not_needed"})
        self.assertEqual(block["ci"], "off_by_this_block")
        self.assertNotIn("words", block)
        self.assertEqual(self.gh_calls("variable set"), 1)
        self.assertIn("--body", self.logged_arguments("gh")[1])
        self.assertEqual(self.read_fixture_variable(), "false")
        status = self.command("status")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        self.assertIn(": rendering\n", status.stdout)
        self.assertNotIn("nate's words", status.stdout)
        self.assertNotIn("nate:", status.stdout)

    def test_invalid_duration_writes_nothing(self) -> None:
        for hours in ("0", "-1", "nan", "inf", "bad", "2.1"):
            with self.subTest(hours=hours):
                result = self.command("block", "--holder", "alice", "--for", "rendering", "--hours", hours)
                expected = ("mac_test: a hold lasts at most 2 hours. "
                            + "To hold the Mac longer, run the same command again before the hold ends.\n"
                            if hours == "2.1" else
                            "mac_test: a Mac block needs an end time. Give --hours N, more than 0 and at most 2.\n")
                self.assert_command(result, 2, expected)
                self.assertFalse((self.state_directory / "block.json").exists())
                self.assertEqual(self.logged_arguments("gh"), [])

    def test_missing_duration_refuses_creation_and_renewal(self) -> None:
        arguments = ("block", "--holder", "alice", "--for", "rendering")
        expected = "mac_test: a Mac block needs an end time. Give --hours N, more than 0 and at most 2.\n"
        self.assert_command(self.command(*arguments), 2, expected)
        self.assertFalse((self.state_directory / "block.json").exists())
        self.assertEqual(self.logged_arguments("gh"), [])
        block = self.active_block()
        self.clear_log("gh")
        self.assert_command(self.command(*arguments), 2, expected)
        self.assertEqual(self.block_state(), block)
        self.assertEqual(self.logged_arguments("gh"), [])

    def test_queued_or_in_progress_run_without_mac_job_is_busy(self) -> None:
        now = datetime(2026, 11, 12, 20, tzinfo=timezone.utc)
        active_runs: tuple[tuple[str, str, float, list[GhJob], str], ...] = (
            ("queued", "queued", 1, [], "ci_job"),
            ("in_progress", "in_progress", 1, [], "ci_job"),
            ("Mac queued", "in_progress", 1, [{"name": CI_JOB, "status": "queued"}], "ci_job"),
            ("Mac running", "in_progress", 1, [{"name": CI_JOB, "status": "in_progress"}], "ci_mac_job"),
            ("old queued", "queued", 61, [], ""),
            ("old in_progress", "in_progress", 61, [], "ci_job"),
            ("at limit", "queued", 60, [], "ci_job"),
            ("configured limit", "queued", 45, [], ""),
            ("old with job", "queued", 61, [{"name": "Linux", "status": "completed"}], "ci_job"),
            ("missing time", "queued", 61, [], "ci_unknown"),
            ("invalid time", "queued", 61, [], "ci_unknown"),
            ("no time zone", "in_progress", 61, [], "ci_unknown"),
        )
        for case, status, age_minutes, jobs, waiting in active_runs:
            with self.subTest(case=case):
                (self.state_directory / "block.json").unlink(missing_ok=True)
                self.write_config(ci_jobless_queued_minutes="30" if case == "configured limit" else "60")
                run: GhRun = {"databaseId": 40}
                if case != "missing time":
                    run["createdAt"] = (now - timedelta(minutes=age_minutes)).isoformat()
                if case == "invalid time":
                    run["createdAt"] = "not a timestamp"
                elif case == "no time zone":
                    run["createdAt"] = "2026-11-12T18:59:00"
                self.gh["variable"] = "true"
                self.gh["queued"] = [run] if status == "queued" else []
                self.gh["in_progress"] = [run] if status == "in_progress" else []
                self.gh["jobs"] = {"40": jobs}
                self.sync_gh()

                with mock.patch.object(mac_test, "utc_now", return_value=now):
                    result = self.command(
                        "block", "--hours", "1", "--holder", "alice", "--for", "rendering"
                    )

                self.assertEqual(
                    result.returncode, 0, result.stdout + result.stderr
                )
                block = self.block_state()
                if waiting:
                    if waiting == "ci_job":
                        self.assertIn("a CI run may still use the Mac", result.stdout)
                    elif waiting == "ci_mac_job":
                        self.assertIn("hana CI is running on the Mac", result.stdout)
                    else:
                        self.assertIn("gh returned invalid JSON", result.stdout)
                    self.assertEqual(block["state"], "pending")
                    self.assertEqual(block["waiting_on"], {"kind": waiting})
                    decoded = mac_test.read_block(self.state_directory / "block.json")
                    self.assertIsInstance(decoded, mac_test.PendingMacBlock)
                    assert isinstance(decoded, mac_test.PendingMacBlock)
                    self.assertEqual(mac_test.block_record(decoded)["waiting_on"], {"kind": waiting})
                    self.assertEqual(mac_test.pending_wait_text(decoded.waiting_on),
                        "hana CI is running on the Mac" if waiting == "ci_mac_job" else
                        "a CI run may still use the Mac" if waiting == "ci_job" else "CI could not be checked")
                else:
                    self.assertEqual(block["state"], "active")

    def test_completed_skipped_mac_job_is_idle(self) -> None:
        self.gh["queued"] = [{"databaseId": 42, "createdAt": datetime.now(timezone.utc).isoformat()}]
        self.gh["jobs"] = {
            "42": [
                {"name": CI_JOB, "status": "completed", "conclusion": "skipped"}
            ]
        }
        self.sync_gh()

        result = self.command("block", "--hours", "1", "--holder", "alice", "--for", "rendering")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.block_state()["state"], "active")

    def test_busy_ci_keeps_block_pending_until_watch_sends_once(self) -> None:
        for status, kind, text in (
            ("queued", "ci_job", "a CI run may still use the Mac. Nothing new starts there, "
             + "and you get a message when CI no longer needs the Mac."),
            ("in_progress", "ci_mac_job", "hana CI is running on the Mac. Nothing new starts there, "
             + "and you get a message when it finishes."),
        ):
            with self.subTest(status=status):
                self.clear_log("send-delivered")
                (self.stub_directory / "send-keys.json").unlink(missing_ok=True)
                self.gh["queued"] = [{"databaseId": 41, "createdAt": datetime.now(timezone.utc).isoformat()}]
                self.gh["jobs"] = {"41": [{"name": CI_JOB, "status": status, "conclusion": ""}]}
                self.sync_gh()
                pending = self.command("block", "--hours", "1", "--holder", "alice", "--for", "rendering")
                block = self.block_state()
                self.assert_command(pending, 0, f"Block pending for alice: {text}\n" + self.expiry_line(block))
                self.assertEqual(block["state"], "pending")
                self.assertEqual(block["waiting_on"], {"kind": kind})

                self.gh["variable"] = "false"
                self.gh["queued"] = []
                self.gh["jobs"] = {}
                self.sync_gh()
                watcher = self.start_command("watch")
                # Read the saved receipt after the sender finishes.
                active = self.wait_for_free_message({"kind": "sent"})
                self.assertEqual(active["state"], "active")
                deliveries = self.logged_arguments("send-delivered")
                self.assertEqual(len(deliveries), 1)
                self.assertIn("CI's hold on the Mac ended", deliveries[0][-1])

                unblocked = self.command("unblock", "--holder", "alice")
                self.assertEqual(unblocked.returncode, 0, unblocked.stdout + unblocked.stderr)
                stdout, stderr = watcher.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                self.assertEqual(watcher.returncode, 0, stdout + stderr)
                self.assertEqual(len(self.logged_arguments("send-delivered")), 1)

    def test_failed_busy_check_records_unknown_ci(self) -> None:
        self.gh["failures"] = [
            {"match": "run list", "line": "API unavailable", "status": 1}
        ]
        self.sync_gh()
        result = self.command("block", "--hours", "1", "--holder", "alice", "--for", "rendering")
        block = self.block_state()
        self.assert_command(
            result,
            0,
            "Block pending for alice: CI could not be checked (API unavailable). "
            + "Nothing new starts there, and you get a message once CI's Mac job is "
            + "known to be idle.\n"
            + self.expiry_line(block),
        )
        self.assertEqual(block["waiting_on"], {"kind": "ci_unknown"})

    def test_unblock_restores_only_a_switch_owned_by_the_block(self) -> None:
        owned = self.active_block()
        self.clear_log("gh")
        result = self.command("unblock", "--holder", "alice")
        self.assert_command(
            result,
            0,
            "Mac unblocked; CI may use the Mac again.\n"
            + "No CI run skipped the macOS job under this block.\n",
        )
        self.assertEqual(self.gh_calls("variable set"), 1)
        self.assertFalse((self.state_directory / "block.json").exists())
        self.assertIn("since", owned)

        self.gh["variable"] = "false"
        self.sync_gh()
        elsewhere = self.active_block()
        self.assertEqual(elsewhere["ci"], "off_before")
        self.clear_log("gh")
        result = self.command("unblock", "--holder", "alice")
        self.assertTrue(
            result.stdout.startswith("Mac unblocked; CI's Mac switch was already off and stays off.\n")
        )
        self.assertEqual(self.gh_calls("variable set"), 0)

    def test_unblock_opens_the_mac_and_transfers_ci_recovery_to_the_next_block(self) -> None:
        block = self.active_block()
        self.gh["variable"] = "false"
        self.gh["failures"] = [
            {"match": "variable set", "line": "permission denied", "status": 1}
        ]
        self.sync_gh()
        result = self.command("unblock", "--holder", "alice")
        self.assert_command(result, 2, "The hold ended. The Mac takes queue work. Hana CI on the Mac stays off "
                            + "(permission denied). Run github-warmup.\n")
        self.assertFalse((self.state_directory / "block.json").exists())
        paths = mac_test.StatePaths(self.state_directory)
        self.assertIsInstance(mac_test.read_ci_restore(paths), mac_test.CiRestoreDue)
        self.assertEqual([(row["event"], row["hold_key"]) for row in self.hold_events(2)],
                         [("began", block["since"]), ("ended", block["since"])])
        self.assertEqual(len(self.logged_arguments("send-delivered")), 1)
        owner = self.start_child()
        self.assert_command(self.command("claim", "--pid", str(owner.pid), "--what", "alpha tests",
                            environment={**self.environment, "CLAUDE_CODE_SESSION_ID": "other"}), 0, "claimed\n")
        self.assert_command(self.release_claim(owner.pid), 0, "")
        self.gh["failures"] = []
        self.sync_gh()
        self.assertEqual(self.active_block("bob")["ci"], "off_by_this_block")
        self.assertIsInstance(mac_test.read_ci_restore(paths), mac_test.NoCiRestoreDue)
        self.assertEqual(self.command("unblock", "--holder", "bob").returncode, 0)
        self.assertEqual(self.read_fixture_variable(), "true")

    def test_expired_block_restores_switch_and_messages_both_recipients(self) -> None:
        now = datetime.now(timezone.utc)
        block = self.write_block(
            holder="alice",
            reason="rendering",
            since=now - timedelta(hours=2),
            expires=now - timedelta(minutes=1),
            session="holder-session",
            showrunner="showrunner-one",
            free_message={"kind": "not_needed"},
        )
        result = self.command("status")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.state_directory / "block.json").exists())
        self.assertEqual([(row["event"], row["hold_key"]) for row in self.hold_events()], [("ended", block["since"])])
        self.assertEqual(self.gh_calls("variable set"), 1)
        deliveries = self.logged_arguments("send-delivered")
        self.assertEqual(len(deliveries), 2)
        self.assertEqual(deliveries[0][:2], ["--to", f"uds:{self.stub_directory / 'session.sock'}"])
        self.assertEqual(deliveries[1][:2], ["--to", "showrunner-one"])
        expiry = self.local_time(cast(str, block["expires"]), include_day=True)
        for delivery in deliveries:
            text = delivery[delivery.index("--text") + 1]
            self.assertIn(f"reached its time limit at {expiry} and lifted by itself.", text)
            self.assertIn("CI may use the Mac again.", text)
            self.assertIn("No CI run skipped the macOS job under this block.", text)

    def test_interrupted_expiry_repeats_the_failure_notice_without_duplicate_delivery(self) -> None:
        now = datetime.now(timezone.utc)
        _ = self.write_block(since=now - timedelta(hours=2), expires=now - timedelta(minutes=1),
                             free_message={"kind": "not_needed"})
        self.gh["failures"] = [{"match": "variable set", "line": "permission denied", "status": 1}]
        self.sync_gh()
        with mock.patch.object(mac_test, "send_to_block_recipients", side_effect=InterruptedError):
            _ = self.command("status")
        paths = mac_test.StatePaths(self.state_directory)
        self.assertIsInstance(mac_test.read_ci_restore(paths), mac_test.CiRestoreDue)
        self.assertIsInstance(mac_test.read_block(paths.block), mac_test.ActiveMacBlock)
        with mock.patch.object(mac_test, "remove_block", side_effect=InterruptedError):
            _ = self.command("status")
        self.assertEqual(len(self.logged_arguments("send-delivered")), 1)
        self.assertEqual(self.command("status").returncode, 0)
        self.assertIsInstance(mac_test.read_block(paths.block), mac_test.NoMacBlock)
        self.assertEqual(len(self.logged_arguments("send-delivered")), 1)
        self.assertEqual(self.gh_calls("variable set"), 1)

    def test_interrupted_recovery_preserves_the_notice_until_delivery(self) -> None:
        now = datetime.now(timezone.utc)
        _ = self.write_block(since=now - timedelta(hours=2), expires=now - timedelta(minutes=1),
                             free_message={"kind": "not_needed"})
        self.gh["failures"] = [{"match": "variable set", "line": "permission denied", "status": 1}]
        self.sync_gh()
        self.assertEqual(self.command("status").returncode, 0)
        self.gh["failures"] = []
        self.sync_gh()
        with mock.patch.object(mac_test, "utc_now", return_value=now + timedelta(minutes=61)):
            with mock.patch.object(mac_test, "skipped_ci_runs", side_effect=InterruptedError):
                _ = self.command("status")
            paths = mac_test.StatePaths(self.state_directory)
            self.assertIsInstance(mac_test.read_ci_restore(paths), mac_test.CiRestoreDue)
            self.assertEqual(self.command("status").returncode, 0)
            self.assertIsInstance(mac_test.read_ci_restore(paths), mac_test.NoCiRestoreDue)
        messages = self.logged_arguments("send-delivered")
        self.assertEqual(len(messages), 2)
        self.assertIn("CI may use the Mac again.", messages[-1][-1])

    def test_expiry_restore_failure_opens_the_mac_and_starts_watcher(self) -> None:
        now = datetime.now(timezone.utc)
        block = self.write_block(
            since=now - timedelta(hours=2),
            expires=now - timedelta(minutes=1),
            showrunner="showrunner-one",
            free_message={"kind": "not_needed"},
        )
        self.gh["failures"] = [
            {"match": "variable set", "line": "permission denied", "status": 1}
        ]
        self.sync_gh()
        result = self.command("status")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.state_directory / "block.json").exists())
        self.assertEqual([(row["event"], row["hold_key"]) for row in self.hold_events()], [("ended", block["since"])])
        due = mac_test.read_ci_restore(mac_test.StatePaths(self.state_directory))
        self.assertIsInstance(due, mac_test.CiRestoreDue)
        deliveries = self.logged_arguments("send-delivered")
        self.assertEqual([call[1] for call in deliveries], ["alice", "showrunner-one"])
        for delivery in deliveries:
            self.assertIn("The hold ended. The Mac takes queue work.", delivery[-1])
            self.assertIn("--repeat-minutes", delivery)
            self.assertEqual(delivery[delivery.index("--repeat-minutes") + 1], "60")
        self.assertEqual(len(self.logged_arguments("systemd-run")), 1)

    def test_active_expired_block_with_failed_switch_back_status_names_pending_restore(
        self,
    ) -> None:
        now = datetime.now(timezone.utc)
        _ = self.write_block(
            since=now - timedelta(hours=2),
            expires=now - timedelta(minutes=1),
            free_message={"kind": "not_needed"},
        )
        self.gh["failures"] = [
            {"match": "variable set", "line": "gpg-agent is cold", "status": 1}
        ]
        self.sync_gh()

        status = self.command("status")

        self.assert_command(status, 0, "free\nno block\nThe hold ended. The Mac takes queue work. "
                            + "Hana CI on the Mac stays off (gpg-agent is cold). Run github-warmup.\n")

    def test_pending_expired_block_with_failed_switch_back_status_names_pending_restore(
        self,
    ) -> None:
        now = datetime.now(timezone.utc)
        _ = self.write_block(
            since=now - timedelta(hours=2),
            expires=now - timedelta(minutes=1),
            state="pending",
            waiting_on={"kind": "ci_job"},
        )
        self.gh["failures"] = [
            {"match": "variable set", "line": "gpg-agent is cold", "status": 1}
        ]
        self.sync_gh()

        status = self.command("status")

        self.assert_command(status, 0, "free\nno block\nThe hold ended. The Mac takes queue work. "
                            + "Hana CI on the Mac stays off (gpg-agent is cold). Run github-warmup.\n")

    def test_unexpired_block_status_has_no_stuck_lift_line(self) -> None:
        now = datetime.now(timezone.utc)
        block = self.write_block(
            since=now - timedelta(hours=1),
            expires=now + timedelta(hours=1),
            free_message={"kind": "not_needed"},
        )

        status = self.command("status")

        self.assert_command(
            status,
            0,
            "free\n"
            + f"blocked by alice since {self.local_time(cast(str, block['since']), include_day=True)}, "
            + f"lifts {self.local_time(cast(str, block['expires']), include_day=True)}: release work\n"
            + "CI's Mac switch: off (this block)\n",
        )

    def test_failed_switch_off_on_new_block_status_has_no_stuck_lift_line(
        self,
    ) -> None:
        self.gh["failures"] = [
            {"match": "variable set", "line": "request lost", "status": 1}
        ]
        self.sync_gh()
        blocked = self.command("block", "--hours", "1", "--holder", "alice", "--for", "rendering")
        self.assertEqual(blocked.returncode, 2, blocked.stdout + blocked.stderr)
        block = self.block_state()

        status = self.command("status")

        self.assert_command(
            status,
            0,
            "free\n"
            + f"blocked by alice since {self.local_time(cast(str, block['since']), include_day=True)}, "
            + f"lifts {self.local_time(cast(str, block['expires']), include_day=True)}: rendering\n"
            + "CI's Mac switch: still on (request lost)\n",
        )

    def test_immediately_expired_renewal_reports_switch_restore_failure(
        self,
    ) -> None:
        _ = self.write_block(
            free_message={"kind": "not_needed"},
            ci="off_unconfirmed",
        )
        self.gh["failures"] = [
            {"match": "variable set", "line": "cold signing agent", "status": 1}
        ]
        self.sync_gh()

        renewed = self.command(
            "block",
            "--holder",
            "alice",
            "--for",
            "renewed work",
            "--hours",
            "0.0000000001",
        )

        self.assertEqual(renewed.returncode, 2, renewed.stdout + renewed.stderr)
        self.assertIn(
            "Hana CI on the Mac stays off (cold signing agent). Run github-warmup.\n",
            renewed.stdout,
        )
        self.assertNotIn("unknown error", renewed.stdout)

    def test_watcher_retries_ci_hourly_until_recovery(self) -> None:
        now = datetime.now(timezone.utc)
        _ = self.write_block(since=now - timedelta(hours=2), expires=now - timedelta(minutes=1),
                             free_message={"kind": "not_needed"})
        self.gh["variable"] = "false"
        self.gh["failures"] = [{"match": "variable set", "line": "authentication required", "status": 1}]
        self.sync_gh()
        minutes = iter((59, 60, 120))
        instant = now

        def advance() -> float:
            nonlocal instant
            minute = next(minutes)
            instant = now + timedelta(minutes=minute)
            if minute == 60:
                self.assertEqual(self.gh_calls("variable set"), 1)
            if minute == 120:
                self.assertEqual(self.gh_calls("variable set"), 2)
                self.assertEqual(len(self.logged_arguments("send-delivered")), 2)
                self.gh["failures"] = []
                self.sync_gh()
            return 0

        with mock.patch.object(mac_test, "utc_now", lambda: instant), mock.patch.object(mac_test, "watch_interval", advance):
            self.assert_command(self.command("watch"), 0, "")
        self.assertEqual(self.gh_calls("variable set"), 3)
        self.assertEqual(self.read_fixture_variable(), "true")
        self.assertIsInstance(mac_test.read_ci_restore(mac_test.StatePaths(self.state_directory)), mac_test.NoCiRestoreDue)
        self.assert_command(self.command("status"), 0, "free\nno block\nCI's Mac switch: on\n")
        messages = self.logged_arguments("send-delivered")
        self.assertEqual(len(messages), 3)
        self.assertIn("CI may use the Mac again.", messages[-1][-1])

    def test_claim_block_reader_keeps_expired_block_without_writes(self) -> None:
        now = datetime.now(timezone.utc)
        _ = self.write_block(
            since=now - timedelta(hours=2),
            expires=now - timedelta(minutes=1),
            free_message={"kind": "not_needed"},
        )
        paths = mac_test.StatePaths(self.state_directory)
        before = paths.block.read_bytes()
        with mock.patch("subprocess.run", side_effect=AssertionError("State reading stays local")):
            with mock.patch("subprocess.Popen", side_effect=AssertionError("State reading stays local")):
                block = mac_test.read_claim_block(paths)
        self.assertIsInstance(block, mac_test.ActiveMacBlock)
        if isinstance(block, mac_test.ActiveMacBlock):
            self.assertLess(block.expires, now)
        self.assertEqual(paths.block.read_bytes(), before)
        self.assertEqual(tuple(self.state_directory.iterdir()), (paths.block,))
        paths.block.unlink()
        self.assertIsInstance(mac_test.read_claim_block(paths), mac_test.NoMacBlock)
        self.assertEqual(tuple(self.state_directory.iterdir()), ())

    def test_invalid_claim_block_raises_native_state_read_error(self) -> None:
        self.state_directory.mkdir()
        paths = mac_test.StatePaths(self.state_directory)
        _ = paths.block.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(mac_test.StateReadError, "invalid block record"):
            _ = mac_test.read_claim_block(paths)

    def test_invalid_claim_record_raises_native_state_read_error(self) -> None:
        self.state_directory.mkdir()
        paths = mac_test.StatePaths(self.state_directory)
        _ = paths.run.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(mac_test.StateReadError, "invalid run record"):
            _ = mac_test.read_run(paths.run)

    def test_claim_passes_after_expiry_while_ci_restore_is_due(self) -> None:
        now = datetime.now(timezone.utc)
        _ = self.write_block(since=now - timedelta(hours=2), expires=now - timedelta(minutes=1),
                             free_message={"kind": "not_needed"})
        self.gh["failures"] = [{"match": "variable set", "line": "authentication required", "status": 1}]
        self.sync_gh()
        status = self.command("status")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        self.assertFalse((self.state_directory / "block.json").exists())
        self.assert_command(self.command("claim", "--pid", str(os.getpid()), "--what", "nextest hana",
                            environment={**self.environment, "CLAUDE_CODE_SESSION_ID": "other"}), 0, "claimed\n")
        self.assertEqual(len(self.logged_arguments("send-delivered")), 1)
        self.assertIsInstance(mac_test.read_ci_restore(mac_test.StatePaths(self.state_directory)), mac_test.CiRestoreDue)

    def test_unblock_lifts_owned_switch_when_repository_is_removed(self) -> None:
        self.write_config(ci_repo="")
        _ = self.write_block(free_message={"kind": "not_needed"})
        result = self.command("unblock", "--holder", "alice")
        self.assert_command(result, 0, "Mac unblocked.\n")
        self.assertFalse((self.state_directory / "block.json").exists())
        self.assertEqual(self.logged_arguments("gh"), [])

    def test_expiry_lifts_owned_switch_when_repository_is_removed(self) -> None:
        self.write_config(ci_repo="")
        now = datetime.now(timezone.utc)
        _ = self.write_block(
            since=now - timedelta(hours=2),
            expires=now - timedelta(minutes=1),
            free_message={"kind": "not_needed"},
        )
        result = self.command("status")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.state_directory / "block.json").exists())
        self.assertEqual(self.logged_arguments("gh"), [])
        deliveries = self.logged_arguments("send-delivered")
        self.assertEqual(len(deliveries), 1)
        text = deliveries[0][deliveries[0].index("--text") + 1]
        self.assertNotIn("CI may use the Mac again.", text)
        self.assertNotIn("skipped the macOS job", text)

    def test_expiry_warning_is_delivered_once_for_each_expiry(self) -> None:
        now = datetime.now(timezone.utc)
        block = self.write_block(
            since=now - timedelta(hours=1),
            expires=now + timedelta(minutes=5),
            free_message={"kind": "not_needed"},
        )
        first = self.command("status")
        second = self.command("status")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        deliveries = self.logged_arguments("send-delivered")
        self.assertEqual(len(deliveries), 1)
        warning = deliveries[0]
        self.assertEqual(warning[:2], ["--to", "alice"])
        self.assertEqual(warning[warning.index("--repeat-minutes") + 1], "1440")
        self.assertIn(cast(str, block["expires"]), warning[warning.index("--key") + 1])

    def test_renewal_keeps_since_and_updates_expiry_session_and_reason(self) -> None:
        environment = {**self.environment, "CLAUDE_CODE_SESSION_ID": "first-session"}
        first = self.command(
            "block",
            "--holder",
            "alice",
            "--for",
            "first reason",
            "--hours",
            "1",
            environment=environment,
        )
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        original = self.block_state()
        environment["CLAUDE_CODE_SESSION_ID"] = "second-session"
        command_time = datetime.now(timezone.utc)
        instant = command_time
        lock = mac_test.locked

        @contextmanager
        def delayed_lock(path: Path) -> Generator[None, None, None]:
            nonlocal instant
            instant = command_time + timedelta(minutes=5)
            with lock(path):
                yield

        with mock.patch.object(mac_test, "utc_now", lambda: instant), mock.patch.object(mac_test, "locked", delayed_lock):
            renewed = self.command(
                "block",
                "--holder",
                "alice",
                "--for",
                "second reason",
                "--hours",
                "2",
                "--showrunner",
                "showrunner-two",
                environment=environment,
            )
        self.assertEqual(renewed.returncode, 0, renewed.stdout + renewed.stderr)
        replacement = self.block_state()
        self.assertEqual(replacement["since"], original["since"])
        self.assertNotEqual(replacement["expires"], original["expires"])
        self.assertEqual(datetime.fromisoformat(cast(str, replacement["expires"])), command_time + timedelta(hours=2))
        self.assertEqual(replacement["session"], "second-session")
        self.assertEqual(replacement["showrunner"], "showrunner-two")
        self.assertEqual(replacement["for"], "second reason")
        self.assertEqual(replacement["state"], original["state"])
        self.assertEqual(replacement["ci"], original["ci"])
        old_end = datetime.fromisoformat(cast(str, original["expires"]))
        with mock.patch.object(mac_test, "utc_now", return_value=old_end):
            self.assertEqual(self.command("status").returncode, 0)
        self.assertEqual(self.block_state(), replacement)
        self.assertEqual([row["event"] for row in self.hold_events()], ["began"])

    def test_skipped_runs_are_grouped_by_branch(self) -> None:
        _ = self.active_block()
        self.gh["variable"] = "false"
        self.gh["created"] = [
            {"databaseId": 3, "headBranch": "zeta", "headSha": "333333333abcdef"},
            {"databaseId": 2, "headBranch": "alpha", "headSha": "222222222abcdef"},
            {"databaseId": 1, "headBranch": "alpha", "headSha": "111111111abcdef"},
        ]
        self.gh["jobs"] = {
            "3": [{"name": CI_JOB, "conclusion": "skipped"}],
            "2": [{"name": CI_JOB, "conclusion": "skipped"}],
            "1": [{"name": CI_JOB, "conclusion": "skipped"}],
        }
        self.sync_gh()
        result = self.command("unblock", "--holder", "alice")
        self.assert_command(
            result,
            0,
            "Mac unblocked; CI may use the Mac again.\n"
            + "CI runs that skipped the macOS job under this block:\n"
            + "  alpha: 2 runs, newest 222222222\n"
            + "  zeta: 1 runs, newest 333333333\n"
            + "Run CI again on each branch's newest commit to make up its macOS check: "
            + "gh workflow run ci.yml --repo hanallc/hana --ref <branch>\n",
        )

    def test_skipped_run_report_handles_none_failure_and_two_hundred(self) -> None:
        _ = self.active_block()
        self.gh["variable"] = "false"
        self.gh["failures"] = [
            {"match": "created=", "line": "list failed", "status": 1}
        ]
        self.sync_gh()
        failed = self.command("unblock", "--holder", "alice")
        self.assertEqual(failed.returncode, 0, failed.stdout + failed.stderr)
        self.assertIn(
            "Could not list the CI runs that skipped the macOS job: list failed\n",
            failed.stdout,
        )

        self.gh["failures"] = []
        self.gh["variable"] = "true"
        self.gh["created"] = []
        self.sync_gh()
        _ = self.active_block()
        self.gh["variable"] = "false"
        self.gh["created"] = [
            {
                "databaseId": index,
                "headBranch": "alpha",
                "headSha": f"{index:09d}abcdef",
            }
            for index in range(SKIPPED_REPORT_RUNS, 0, -1)
        ]
        self.gh["jobs"] = {
            str(index): [{"name": "another job", "conclusion": "success"}]
            for index in range(1, SKIPPED_REPORT_RUNS + 1)
        }
        self.gh["jobs"]["1"] = [{"name": CI_JOB, "conclusion": "skipped"}]
        self.gh["created"].append({"databaseId": 0, "headBranch": "outside-cap", "headSha": "000000000abcdef"})
        self.gh["jobs"]["0"] = [{"name": CI_JOB, "conclusion": "skipped"}]
        self.sync_gh()
        _ = self.write_block(free_message={"kind": "not_needed"}, ci="off_before")
        self.clear_log("gh")
        capped = self.command("unblock", "--holder", "alice")
        self.assertEqual(capped.returncode, 0, capped.stdout + capped.stderr)
        self.assertLessEqual(len(self.logged_arguments("gh")), 2)
        self.assertEqual(self.gh_calls("api graphql"), 1)
        self.assertEqual(self.gh_calls("run view"), 0)
        self.assertIn("  alpha: 1 runs, newest 000000001\n", capped.stdout)
        self.assertNotIn("outside-cap", capped.stdout)
        self.assertIn(
            "Only the newest 200 runs were looked at; older ones under this block are not listed.\n",
            capped.stdout,
        )

    def test_empty_skipped_run_report_starts_no_job_lookup(self) -> None:
        _ = self.write_block(free_message={"kind": "not_needed"}, ci="off_before")

        result = self.command("unblock", "--holder", "alice")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("No CI run skipped the macOS job under this block.\n", result.stdout)
        self.assertEqual(len(self.logged_arguments("gh")), 1)
        self.assertEqual(self.gh_calls("api graphql"), 0)

    def test_failed_batched_jobs_keep_unblock_success_and_report_the_error(self) -> None:
        _ = self.write_block(free_message={"kind": "not_needed"}, ci="off_before")
        self.gh["created"] = [{"databaseId": 1, "headBranch": "alpha", "headSha": "abcdef123456"}]
        self.gh["jobs"] = {"1": [{"name": CI_JOB, "conclusion": "skipped"}]}
        self.gh["failures"] = [{"match": "api graphql", "line": "job lookup failed", "status": 1}]
        self.sync_gh()

        result = self.command("unblock", "--holder", "alice")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Could not list the CI runs that skipped the macOS job: job lookup failed\n", result.stdout)
        self.assertNotIn("  alpha:", result.stdout)
        self.assertFalse((self.state_directory / "block.json").exists())

    def test_partial_batched_jobs_never_report_known_runs_as_a_complete_report(self) -> None:
        self.gh["created"] = [
            {"databaseId": 2, "headBranch": "alpha", "headSha": "222222222abcdef"},
            {"databaseId": 1, "headBranch": "beta", "headSha": "111111111abcdef"},
        ]
        known = {"id": "suite-2", "checkRuns": {"totalCount": 1}}
        answers: tuple[dict[str, object], ...] = (
            {"data": {"batch0": [known]}},
            {"data": {"batch0": [known, None]}},
            {"data": {"batch0": [known, {"id": "suite-1", "checkRuns": {}}]}},
            {"data": {"batch0": [known, known]}},
            {"data": {"batch0": [known, {"id": "suite-1", "checkRuns": {"totalCount": 0}}]},
             "errors": [{"message": "partial response"}]},
        )
        for answer in answers:
            with self.subTest(answer=answer):
                _ = self.write_block(free_message={"kind": "not_needed"}, ci="off_before")
                self.gh["graphql"] = answer
                self.sync_gh()

                result = self.command("unblock", "--holder", "alice")

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Could not list the CI runs that skipped the macOS job: gh returned invalid JSON\n",
                              result.stdout)
                self.assertNotIn("  alpha:", result.stdout)
                self.assertNotIn("No CI run skipped", result.stdout)

    def test_expiry_message_uses_batched_skipped_jobs(self) -> None:
        now = datetime.now(timezone.utc)
        _ = self.write_block(since=now - timedelta(hours=2), expires=now - timedelta(seconds=1),
                             free_message={"kind": "not_needed"}, ci="off_before")
        self.gh["created"] = [{"databaseId": 1, "headBranch": "alpha", "headSha": "abcdef123456"}]
        self.gh["jobs"] = {"1": [{"name": CI_JOB, "conclusion": "skipped"}]}
        self.sync_gh()

        result = self.command("status")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        delivered = self.logged_arguments("send-delivered")
        self.assertTrue(any("  alpha: 1 runs, newest abcdef123" in message[-1] for message in delivered))
        self.assertEqual(self.gh_calls("api graphql"), 1)
        self.assertEqual(self.gh_calls("run view"), 0)
        self.assertFalse((self.state_directory / "block.json").exists())

    def test_failed_switch_on_block_is_retried_by_status(self) -> None:
        self.gh["failures"] = [
            {"match": "variable get", "line": "authentication required", "status": 1},
            {"match": "run list", "line": "authentication required", "status": 1},
        ]
        self.sync_gh()
        blocked = self.command("block", "--hours", "1", "--holder", "alice", "--for", "rendering")
        block = self.block_state()
        self.assertEqual(blocked.returncode, 2, blocked.stdout + blocked.stderr)
        self.assertIn(
            "CI can still use the Mac: authentication required. Run github-warmup, then block again.\n",
            blocked.stdout,
        )
        self.assertEqual(block["ci"], "still_on")

        self.gh["failures"] = []
        self.sync_gh()
        status = self.command("status")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        self.assertEqual(self.block_state()["ci"], "off_by_this_block")
        self.assertEqual(self.read_fixture_variable(), "false")

    def test_timed_out_set_is_reconciled_and_restored(self) -> None:
        # The set reaches gh and is applied, then the call times out. Expire
        # it at the subprocess boundary after the stand-in returns: a real
        # short timer can kill the stand-in before it applies under load.
        timeout_stub = r'''
original_run = subprocess.run

def expire_after_set(command, *args, **kwargs):
    if command[:3] == ["gh", "variable", "set"]:
        _ = original_run(command, *args, **kwargs)
        raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))
    return original_run(command, *args, **kwargs)

subprocess.run = expire_after_set
'''
        lifetime = self.root / "child-lifetime" / "sitecustomize.py"
        _ = lifetime.write_text(FIXTURE_CHILD_LIFETIME + timeout_stub)
        blocked = self.start_command(
            "block", "--hours", "1", "--holder", "alice", "--for", "rendering"
        )
        stdout, stderr = blocked.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        _ = lifetime.write_text(FIXTURE_CHILD_LIFETIME)
        self.assertEqual(blocked.returncode, 2, stdout + stderr)
        self.assertIn("CI can still use the Mac:", stdout)
        self.assertEqual(self.block_state()["ci"], "off_unconfirmed")
        self.assertEqual(self.read_fixture_variable(), "false")

        self.gh["variable"] = "false"
        self.sync_gh()
        status = self.command("status")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        self.assertEqual(self.block_state()["ci"], "off_by_this_block")

        self.clear_log("gh")
        unblocked = self.command("unblock", "--holder", "alice")
        self.assertEqual(unblocked.returncode, 0, unblocked.stdout + unblocked.stderr)
        self.assertTrue(
            unblocked.stdout.startswith("Mac unblocked; CI may use the Mac again.\n")
        )
        self.assertEqual(self.read_fixture_variable(), "true")
        self.assertEqual(self.gh_calls("variable set"), 1)

    def test_failed_set_is_restored_even_when_the_variable_remains_on(self) -> None:
        self.gh["failures"] = [
            {"match": "variable set", "line": "request lost", "status": 1}
        ]
        self.sync_gh()
        blocked = self.command("block", "--hours", "1", "--holder", "alice", "--for", "rendering")
        self.assertEqual(blocked.returncode, 2, blocked.stdout + blocked.stderr)
        self.assertIn("CI can still use the Mac: request lost.", blocked.stdout)
        self.assertEqual(self.block_state()["ci"], "off_unconfirmed")
        self.assertEqual(self.read_fixture_variable(), "true")

        self.gh["failures"] = []
        self.sync_gh()
        self.clear_log("gh")
        unblocked = self.command("unblock", "--holder", "alice")
        self.assertEqual(unblocked.returncode, 0, unblocked.stdout + unblocked.stderr)
        self.assertTrue(
            unblocked.stdout.startswith("Mac unblocked; CI may use the Mac again.\n")
        )
        set_call = next(
            call for call in self.logged_arguments("gh")
            if call[:2] == ["variable", "set"]
        )
        self.assertEqual(set_call[set_call.index("--body") + 1], "true")
        self.assertEqual(self.read_fixture_variable(), "true")

    def test_expiry_of_unconfirmed_set_restores_the_switch(self) -> None:
        now = datetime.now(timezone.utc)
        _ = self.write_block(
            since=now - timedelta(hours=2),
            expires=now - timedelta(minutes=1),
            free_message={"kind": "not_needed"},
            ci="off_unconfirmed",
        )
        result = self.command("status")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.state_directory / "block.json").exists())
        self.assertEqual(self.read_fixture_variable(), "true")
        self.assertEqual(self.gh_calls("variable set"), 1)
        delivered = self.logged_arguments("send-delivered")
        self.assertEqual(len(delivered), 1)
        self.assertIn("CI may use the Mac again.", delivered[0][-1])

    def test_gh_timeout_uses_configured_limit(self) -> None:
        self.write_config(gh_timeout_s="0.2")
        # Inject expiry at the subprocess boundary: a real 0.2 s timer can
        # kill the Python gh stand-in before it even starts under load.
        timeout_stub = r'''
from pathlib import Path

original_run = subprocess.run

def expire_gh(command, *args, **kwargs):
    if command[0] == "gh":
        root = Path(os.environ["MAC_TEST_STUB_DIR"])
        with (root / "gh-timeout-limits").open("a") as limits:
            limits.write(str(kwargs.get("timeout")) + "\n")
        raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))
    return original_run(command, *args, **kwargs)

subprocess.run = expire_gh
'''
        _ = (self.root / "child-lifetime" / "sitecustomize.py").write_text(
            FIXTURE_CHILD_LIFETIME + timeout_stub
        )
        process = self.start_command(
            "block", "--hours", "1", "--holder", "alice", "--for", "rendering"
        )
        limits_path = self.stub_directory / "gh-timeout-limits"
        self.wait_for_path(limits_path, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        stdout, stderr = process.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        limits = [float(line) for line in limits_path.read_text().splitlines()]
        self.assertTrue(limits)
        self.assertEqual(limits, [0.2] * len(limits))
        self.assertEqual(process.returncode, 2, stdout + stderr)
        self.assertIn("gh timed out after 0.2 s", stdout)
        self.assertEqual(self.block_state()["ci"], "still_on")

    def test_claim_does_not_wait_for_slow_gh_in_block(self) -> None:
        child = self.start_child()
        self.gh["delays"] = [
            {
                "match": "variable get",
                "seconds": 300.0,
                "marker": "slow-gh-started",
                "release": "continue-gh",
            }
        ]
        self.sync_gh()
        blocker = self.start_command("block", "--hours", "1", "--holder", "alice", "--for", "rendering")
        self.wait_for_path(self.stub_directory / "slow-gh-started")
        claim = self.command("claim", "--pid", str(child.pid), "--what", "alpha tests")
        self.assert_command(claim, 10, "blocked by alice: rendering\n")
        self.assertIsNone(blocker.poll())
        _ = (self.stub_directory / "continue-gh").write_text(
            "continue\n", encoding="utf-8"
        )
        stdout, stderr = blocker.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertEqual(blocker.returncode, 0, stdout + stderr)

    def test_release_starts_watcher_without_gh_or_send(self) -> None:
        child = self.start_child()
        self.claim(child)
        pending = self.command("block", "--hours", "1", "--holder", "alice", "--for", "rendering")
        self.assertEqual(pending.returncode, 0, pending.stdout + pending.stderr)
        self.clear_log("gh")
        self.clear_log("send")
        self.clear_log("systemd-run")
        released = self.release_claim(child.pid)
        self.assert_command(released, 0, "")
        self.assertEqual(self.logged_arguments("gh"), [])
        self.assertEqual(self.logged_arguments("send"), [])
        calls = self.logged_arguments("systemd-run")
        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(call[:5], ["--user", "--collect", "--quiet", "--no-block", "--unit"])
        self.assertIn("--", call)
        command = call[call.index("--") + 1 :]
        self.assertEqual(command[0], "/usr/bin/env")
        self.assertEqual(command[-1], "watch")
        self.assertEqual(self.block_state()["state"], "pending")

    def test_release_start_does_not_import_offload(self) -> None:
        child = self.start_child()
        self.claim(child)
        claim_file = self.state_directory / "run.json"
        record = cast(RunState, json.loads(claim_file.read_text()))
        result = subprocess.run(
            [sys.executable, "-X", "importtime", str(SCRIPT), "release", "--pid", str(child.pid),
             "--claim-id", record["claim_id"], "--episode", record["episode"], "--attempt", record["attempt"]],
            cwd=self.root, env=self.environment, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, check=False, timeout=test_hang_guard.TEST_HANG_GUARD_SECS, pass_fds=(self.writer_write_fd,))
        self.assertEqual(result.returncode, 0, result.stderr)
        imported = {line.rsplit("|", 1)[-1].strip() for line in result.stderr.splitlines()
                    if line.startswith("import time:")}
        self.assertIn("scripts.mac_test.claim_state", imported)
        self.assertNotIn("scripts.mac_test.offload", imported)
        self.assertFalse(claim_file.exists())

    def test_missing_systemd_run_warns_without_changing_block_result(self) -> None:
        self.write_config(ci_repo="")
        (self.bin_directory / "systemd-run").unlink()
        environment = {**self.environment, "PATH": str(self.bin_directory)}
        result = self.command(
            "block", "--hours", "1",
            "--holder",
            "alice",
            "--for",
            "rendering",
            environment=environment,
        )
        block = self.block_state()
        self.assert_command(
            result,
            0,
            "Mac blocked for alice: nothing is running there, it is free now.\n"
            + self.expiry_line(block),
            "warning: the Mac block watcher could not be started\n",
        )

    def test_renewal_waiting_for_watcher_does_not_get_overwritten(self) -> None:
        now = datetime.now(timezone.utc)
        original = self.write_block(
            since=now - timedelta(hours=1),
            expires=now + timedelta(hours=3),
            state="pending",
            waiting_on={"kind": "ci_unknown"},
            ci="off_by_this_block",
        )
        self.gh["variable"] = "false"
        self.gh["delays"] = [
            {"match": "run list", "seconds": test_hang_guard.TEST_HANG_GUARD_SECS, "marker": "watch-gh-started",
             "release": "continue-renewal-gh"}
        ]
        self.sync_gh()
        watcher = self.start_command("watch")
        self.wait_for_path(self.stub_directory / "watch-gh-started")
        environment = {**self.environment, "CLAUDE_CODE_SESSION_ID": "new-session",
                       "MAC_TEST_LOCK_ATTEMPT": str(self.stub_directory / "renewal-lock-attempt")}
        renewal = self.start_command(
            "block",
            "--holder",
            "alice",
            "--for",
            "renewed work",
            "--hours",
            "2",
            environment=environment,
        )
        self.wait_for_path(self.stub_directory / "renewal-lock-attempt")
        _ = (self.stub_directory / "continue-renewal-gh").write_text("continue\n")
        stdout, stderr = renewal.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertEqual(renewal.returncode, 0, stdout + stderr)
        block = self.block_state()
        self.assertEqual(block["for"], "renewed work")
        self.assertEqual(block["session"], "new-session")
        self.assertEqual(block["since"], original["since"])
        watcher.terminate()
        _ = watcher.wait(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)

    def test_unblock_and_expiry_restore_switch_once(self) -> None:
        now = datetime.now(timezone.utc)
        _ = self.write_block(
            since=now - timedelta(hours=2),
            expires=now - timedelta(seconds=1),
            free_message={"kind": "not_needed"},
        )
        self.gh["variable"] = "false"
        self.gh["delays"] = [
            {"match": "variable set", "seconds": test_hang_guard.TEST_HANG_GUARD_SECS, "marker": "restore-started",
             "release": "continue-restore-gh"}
        ]
        self.sync_gh()
        expiry = self.start_command("status")
        self.wait_for_path(self.stub_directory / "restore-started")
        unblock = self.start_command("unblock", "--holder", "alice", environment={
            **self.environment, "MAC_TEST_LOCK_ATTEMPT": str(self.stub_directory / "unblock-lock-attempt")})
        self.wait_for_path(self.stub_directory / "unblock-lock-attempt")
        _ = (self.stub_directory / "continue-restore-gh").write_text("continue\n")
        expiry_output = expiry.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        unblock_output = unblock.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertEqual(expiry.returncode, 0, "".join(expiry_output))
        self.assertEqual(unblock.returncode, 0, "".join(unblock_output))
        self.assertEqual(self.gh_calls("variable set"), 1)
        self.assertFalse((self.state_directory / "block.json").exists())

    def test_second_watcher_exits_while_first_holds_watch_lock(self) -> None:
        now = datetime.now(timezone.utc)
        _ = self.write_block(
            since=now - timedelta(hours=1),
            expires=now + timedelta(hours=3),
            state="pending",
            waiting_on={"kind": "ci_unknown"},
            ci="off_before",
        )
        self.gh["variable"] = "false"
        self.gh["delays"] = [
            {
                "match": "run list",
                "seconds": 300.0,
                "marker": "watch-gh-started",
                "release": "continue-watch-gh",
            }
        ]
        self.sync_gh()
        first = self.start_command("watch")
        self.wait_for_path(self.stub_directory / "watch-gh-started")
        second = self.command("watch")
        self.assert_command(second, 0, "")
        self.assertIsNone(first.poll())
        _ = (self.stub_directory / "continue-watch-gh").write_text(
            "continue\n", encoding="utf-8"
        )
        unblocked = self.command("unblock", "--holder", "alice")
        self.assertEqual(unblocked.returncode, 0, unblocked.stdout + unblocked.stderr)
        stdout, stderr = first.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertEqual(first.returncode, 0, stdout + stderr)

    def test_failed_free_message_stays_owed_and_status_reports_it(self) -> None:
        child = self.start_child()
        self.claim(child, "delta tests")
        blocked = self.command("block", "--hours", "1", "--holder", "dana", "--for", "release work")
        self.assertEqual(blocked.returncode, 0, blocked.stdout + blocked.stderr)
        self.stop_child(child)
        _ = (self.stub_directory / "send-status").write_text("3\n", encoding="utf-8")
        status = self.command("status")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        self.assertIn('The "Mac is free" message has not reached dana yet.\n', status.stdout)
        block = self.block_state()
        free_message = cast(dict[str, object], block["free_message"])
        self.assertEqual(free_message["kind"], "owed")

        (self.stub_directory / "send-status").unlink()
        repeated = self.command("status")
        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        self.assertNotIn('The "Mac is free" message has not reached', repeated.stdout)
        self.assertEqual(self.block_state()["free_message"], {"kind": "sent"})

    def test_failed_session_lookup_sends_to_the_holder(self) -> None:
        now = datetime.now(timezone.utc)
        _ = self.write_block(
            holder="alice",
            since=now - timedelta(hours=1),
            expires=now + timedelta(hours=2),
            session="recorded-session",
            free_message={
                "kind": "owed",
                "what": "render tests",
                "ended": now.isoformat(timespec="seconds"),
            },
            ci="off_before",
        )
        _ = (self.stub_directory / "session-missing").write_text(
            "missing\n", encoding="utf-8"
        )
        result = self.command("status")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        deliveries = self.logged_arguments("send-delivered")
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0][:2], ["--to", "alice"])

    def test_message_timeout_leaves_the_free_message_owed(self) -> None:
        child = self.start_child()
        self.claim(child, "delta tests")
        blocked = self.command("block", "--hours", "1", "--holder", "dana", "--for", "release work")
        self.assertEqual(blocked.returncode, 0, blocked.stdout + blocked.stderr)
        self.stop_child(child)
        _ = (self.stub_directory / "send-delay").write_text(
            "30\n", encoding="utf-8"
        )
        environment = {
            **self.environment,
            "MAC_TEST_MESSAGE_TIMEOUT_S": "0.05",
        }
        status = self.command("status", environment=environment)
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        self.assertIn(
            'The "Mac is free" message has not reached dana yet.\n',
            status.stdout,
        )
        free_message = cast(dict[str, object], self.block_state()["free_message"])
        self.assertEqual(free_message["kind"], "owed")

    def test_status_lines_cover_active_and_pending_local_run(self) -> None:
        now = datetime.now(timezone.utc)
        active = self.write_block(
            since=now - timedelta(hours=1),
            expires=now + timedelta(hours=2),
            free_message={"kind": "not_needed"},
            ci="off_before",
        )
        result = self.command("status")
        self.assertIn(
            f"blocked by alice since {self.local_time(cast(str, active['since']), include_day=True)}, "
            + f"lifts {self.local_time(cast(str, active['expires']), include_day=True)}: release work\n",
            result.stdout,
        )
        self.assertIn("CI's Mac switch: off (set elsewhere)\n", result.stdout)

        (self.state_directory / "block.json").unlink()
        child = self.start_child()
        self.claim(child)
        pending = self.command("block", "--hours", "1", "--holder", "bob", "--for", "local work")
        self.assertEqual(pending.returncode, 0, pending.stdout + pending.stderr)
        status = self.command("status")
        self.assertIn("block pending for bob (a test is running), lifts ", status.stdout)

    def test_status_reports_pending_ci_job_and_unknown_ci(self) -> None:
        self.gh["variable"] = "false"
        self.gh["queued"] = [{"databaseId": 71, "createdAt": datetime.now(timezone.utc).isoformat()}]
        self.gh["jobs"] = {
            "71": [{"name": CI_JOB, "status": "queued", "conclusion": ""}]
        }
        self.sync_gh()
        now = datetime.now(timezone.utc)
        block = self.write_block(
            since=now - timedelta(hours=1),
            expires=now + timedelta(hours=2),
            state="pending",
            waiting_on={"kind": "ci_job"},
            ci="off_before",
        )
        busy = self.command("status")
        self.assertIn(
            "block pending for alice (a CI run may still use the Mac), "
            + f"lifts {self.local_time(cast(str, block['expires']), include_day=True)}: "
            + "release work\n",
            busy.stdout,
        )

        self.gh["queued"] = []
        self.gh["failures"] = [
            {"match": "run list", "line": "API unavailable", "status": 1}
        ]
        self.sync_gh()
        unknown = self.command("status")
        self.assertIn(
            "block pending for alice (CI could not be checked), "
            + f"lifts {self.local_time(cast(str, block['expires']), include_day=True)}: "
            + "release work\n",
            unknown.stdout,
        )

    def test_empty_repository_never_calls_gh(self) -> None:
        self.write_config(ci_repo="")
        blocked = self.command("block", "--hours", "1", "--holder", "alice", "--for", "rendering")
        self.assertEqual(blocked.returncode, 0, blocked.stdout + blocked.stderr)
        self.assertEqual(self.block_state()["ci"], "not_configured")
        status = self.command("status")
        self.assertIn("CI's Mac switch: not configured\n", status.stdout)
        unblocked = self.command("unblock", "--holder", "alice")
        self.assert_command(unblocked, 0, "Mac unblocked.\n")
        self.assertEqual(self.logged_arguments("gh"), [])

    def test_legacy_block_decodes_and_is_upgraded_during_settle(self) -> None:
        since = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(microsecond=0).isoformat()
        self.state_directory.mkdir(parents=True)
        _ = (self.state_directory / "block.json").write_text(
            json.dumps(
                {
                    "holder": "alice",
                    "session": None,
                    "for": "rendering",
                    "since": since,
                    "state": "active",
                }
            ),
            encoding="utf-8",
        )
        decoded = mac_test.read_block(self.state_directory / "block.json")
        self.assertIsInstance(decoded, mac_test.ActiveMacBlock)
        active = cast(mac_test.ActiveMacBlock, decoded)
        self.assertEqual(active.since.isoformat(), since)
        self.assertEqual(active.expires, active.since + timedelta(hours=48))
        self.assertEqual(active.ci, "still_on")
        self.assertIsInstance(active.words, hold_words.WordsNotRecorded)

        status = self.command("status")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        upgraded = self.block_state()
        self.assertEqual(upgraded["version"], 2)
        self.assertEqual(upgraded["since"], since)
        self.assertEqual(upgraded["ci"], "off_by_this_block")
        self.assertNotIn("nate's words", status.stdout)
        released = self.command("unblock", "--holder", "alice")
        self.assertEqual(released.returncode, 0, released.stdout + released.stderr)
        self.assertFalse((self.state_directory / "block.json").exists())

    def test_read_block_rejects_bad_json_missing_key_and_naive_time(self) -> None:
        self.state_directory.mkdir(parents=True)
        path = self.state_directory / "block.json"
        _ = path.write_text("{", encoding="utf-8")
        with self.assertRaises(ValueError):
            _ = mac_test.read_block(path)

        record = self.write_block(free_message={"kind": "not_needed"})
        del record["expires"]
        _ = path.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaises(ValueError):
            _ = mac_test.read_block(path)

        record = self.write_block(
            free_message={"kind": "not_needed"}, ci="off_unconfirmed"
        )
        decoded = mac_test.read_block(path)
        self.assertIsInstance(decoded, mac_test.ActiveMacBlock)
        if isinstance(decoded, mac_test.ActiveMacBlock):
            self.assertEqual(decoded.ci, "off_unconfirmed")

        record["ci"] = "unrecognized"
        _ = path.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaises(ValueError):
            _ = mac_test.read_block(path)

        record = self.write_block(free_message={"kind": "not_needed"})
        record["expires"] = "2026-10-07T12:00:00"
        _ = path.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaises(ValueError):
            _ = mac_test.read_block(path)

    def test_slow_send_does_not_delay_claim(self) -> None:
        child = self.start_child()
        other = self.start_child()
        self.claim(child, "alpha tests")
        blocked = self.command("block", "--hours", "1", "--holder", "alice", "--for", "rendering")
        self.assertEqual(blocked.returncode, 0, blocked.stdout + blocked.stderr)
        self.stop_child(child)
        _ = (self.stub_directory / "send-hold").write_text(
            "hold\n", encoding="utf-8"
        )
        status = self.start_command("status")
        self.wait_for_path(self.stub_directory / "send-started")
        claim = self.command("claim", "--pid", str(other.pid), "--what", "beta tests")
        self.assert_command(claim, 10, "blocked by alice: rendering\n")
        self.assertIsNone(status.poll())
        _ = (self.stub_directory / "send-continue").write_text(
            "continue\n", encoding="utf-8"
        )
        stdout, stderr = status.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertEqual(status.returncode, 0, stdout + stderr)


class MacActivityScriptTests(NotificationGuardedTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        environment = config_environment(folder)
        _ = write_config_fixture(folder / "build_targets.conf", "platform.mac=macos\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment)))

    def test_app_is_active_without_work_but_deps_and_compilers_are_work(self) -> None:
        for executable, work in (("/mirror/target/debug/hana", 0),
                                 ("/mirror/target/debug/deps/hana-abc", 1),
                                 ("/toolchain/bin/cargo", 1), ("/toolchain/bin/rustc", 1),
                                 ("/toolchain/bin/cargo-nextest", 1)):
            with self.subTest(executable=executable):
                # Shell functions supply the Mac process snapshot; execute the actual selector and awk.
                setup = ("id() { echo 501; }\npgrep() { echo 42; }\nlsof() { printf 'p42\nn/mirror\\n'; }\n"
                         + f"ps() {{ printf '42 501 {executable}\\n'; }}\n")
                result = subprocess.run(["bash", "-c", setup + mac_test.mac_activity_script()],
                                        capture_output=True, text=True, timeout=10, check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, f"active=1\nwork={work}\nrc=0\n")

    def test_cargo_subcommands_outside_the_mirror_are_work(self) -> None:
        for executable, active in (("/home/bin/cargo-mend", 1), ("/home/bin/cargo-clippy", 1),
                                   ("/toolchain/bin/cargo", 1), ("/usr/bin/python3", 0)):
            with self.subTest(executable=executable):
                # No process uses the mirror, so only the program name can count the process.
                setup = ("id() { echo 501; }\npgrep() { return 1; }\nlsof() { printf 'p42\\nn/elsewhere\\n'; }\n"
                         + f"ps() {{ printf '42 501 {executable}\\n'; }}\n")
                result = subprocess.run(["bash", "-c", setup + mac_test.mac_activity_script()],
                                        capture_output=True, text=True, timeout=10, check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, f"active={active}\nwork={active}\nrc=0\n")


class ClaimPassEnded(Exception):
    """Stop the test after one claim watcher pass."""


class FenceGroupFailure(Enum):
    NONE = "none"
    HOLDERS_EXIT_DURING_SCAN = "holders exit during scan"
    UNREADABLE_HOLDER_CLOSES_FENCE = "unreadable holder closes fence"
    SIGNAL_DENIED = "signal denied"
    CALLER_GROUP = "caller group at signal time"


class StoppedCopyGroupCase(TypedDict):
    expected: list[str]
    holders_end_on_term: NotRequired[bool]
    pid_loses_fence: NotRequired[bool]
    group_reused: NotRequired[bool]
    unreadable_pids: NotRequired[tuple[int, ...]]
    separate_holder: NotRequired[bool]
    failure: NotRequired[FenceGroupFailure]


class ClaimWatchTests(NotificationGuardedTestCase):
    machine_id: str = "11111111-2222-3333-4444-555555555555"
    original_root: str = ".local/state/mac-test/mirror"
    root: Path = Path()
    paths: mac_test.StatePaths = mac_test.StatePaths(Path())
    now: datetime = datetime(2026, 10, 13, 12, 30, tzinfo=timezone.utc)

    @override
    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = mac_test.StatePaths(self.root / "state")
        self.paths.directory.mkdir()
        config = self.root / "mac_test.conf"
        _ = write_config_fixture(self.root / "build_targets.conf", "platform.mac=macos\n")
        _ = write_config_fixture(config, "host=config-mac\nclaim_idle_minutes=15\nclaim_poll_seconds=60\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.root), "MAC_TEST_STATE_DIR": str(self.paths.directory),
            **config_environment(self.root),
            "MAC_TEST_CONFIG": str(config), "CONF_DIR": str(Path(config).parent), "USER_ZONE": "America/New_York",
            "BUILD_HOLD_DIR": str(self.root / "holders"), "BUILDLOG_DIR": str(self.root / "buildlog"),
            "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions"),
        })))
        _ = self.enterContext(mock.patch.object(process_identity, "process_start", return_value=process_identity.Started("owner-start")))
        _ = self.enterContext(mock.patch.object(subprocess, "run", side_effect=AssertionError("Unexpected external command")))
        _ = self.enterContext(mock.patch.object(subprocess, "Popen", side_effect=AssertionError("Unexpected external command")))
        # No Git call: an unread revision keeps the watcher in this process.
        _ = self.enterContext(mock.patch.object(mac_test, "source_revision", return_value=""))

    @staticmethod
    def run_private_shell(command: str, root: Path,
                          command_runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
                          command_process: type[subprocess.Popen[str]] = subprocess.Popen,
                          command_sleep: Callable[[float], None] = time.sleep) -> subprocess.CompletedProcess[str]:
        with mock.patch.object(subprocess, "Popen", command_process), mock.patch.object(time, "sleep", command_sleep):
            return command_runner(["bash", "-c", command], cwd=root, env=dict(os.environ),
                                  capture_output=True, text=True, check=False, timeout=5)

    def test_complete_idle_config_is_read_once_by_mac_test(self) -> None:
        selected = Path(os.environ["MAC_TEST_CONFIG"])
        _ = write_config_fixture(selected)
        with mock.patch.object(Path, "read_text", autospec=True, side_effect=Path.read_text) as opened:
            _ = mac_test.read_config()
        self.assertEqual([call.args[0] for call in opened.call_args_list], [selected])

    def test_free_now_and_adoption_obey_the_live_lane_check(self) -> None:
        from scripts.build_hold.owning_session import NoOwningSession
        from scripts.mac_test import eligibility

        key = "https://github.com/hanallc/hana"
        scope = claim_state.RepositoryScope("hana", key)
        other: claim_state.ProcessBoundClaim = {
            "claim_id": "other", "episode": "other", "attempt": "other", "submitting_session": "",
            "pid": os.getpid(), "proc_start": "ended-start", "what": "other tests", "worktree": str(self.root),
            "since": self.now.isoformat(),
        }
        mac_test.write_json(self.paths.run, other)
        self.assertEqual(mac_test.free_now(self.paths, eligibility.DEFAULT_MAC_SETTINGS, self.root, mac_scope=scope), "free")
        with mock.patch.object(mac_test, "claim_lane_status", return_value=mac_test.LaneClaimStatus.HELD):
            self.assertEqual(mac_test.free_now(self.paths, eligibility.DEFAULT_MAC_SETTINGS,
                                               self.root, mac_scope=scope), "busy")

        path = mac_test.claim_path(self.paths, scope)
        path.parent.mkdir(parents=True)
        mirror = claim_state.MacRepositoryIdentity(key, scope.name, path.name, path.stem,
                                                   claim_state.KnownMacHistoryKey(key))
        wait: claim_state.ProcessBoundClaim = {
            **other, "claim_id": "wait", "episode": "waiting", "attempt": "first", "proc_start": "owner-start",
            "repo_name": scope.name, "repo_key": key, "mac_repository": mirror.record(),
        }
        mac_test.write_json(path, wait)
        args = mac_test.CliArguments()
        args.pid = args.from_pid = os.getpid()
        args.claim_id, args.episode, args.attempt = wait["claim_id"], wait["episode"], wait["attempt"]
        args.remote, args.worktree = "fixture-mac", str(self.root)
        with claim_state.locked(self.paths.lock):
            with mock.patch.object(mac_test, "claim_lane_status", return_value=mac_test.LaneClaimStatus.HELD):
                result = mac_test.adopt_wait_claim(args, self.paths, scope, session=NoOwningSession())
            self.assertEqual(result, mac_test.ClaimBusy(other))
            kept: claim_state.RemoteJobClaim = {**other, "remote_host": "fixture-mac"}
            mac_test.write_json(self.paths.run, kept)
            result = mac_test.adopt_wait_claim(args, self.paths, scope, session=NoOwningSession())
            self.assertEqual(result, mac_test.ClaimBusy(kept))
            self.paths.run.unlink()
            result = mac_test.adopt_wait_claim(args, self.paths, scope, session=NoOwningSession())
        self.assertIsInstance(result, mac_test.ClaimFinished)

    def test_an_ended_copy_claim_frees_the_lane_for_cleanup(self) -> None:
        """Dec 17 13:09 +07: an ended copy's kept claim made the Mac read busy while status said free."""
        from scripts.mac_test import eligibility

        key = "https://github.com/hanallc/hana"
        scope = claim_state.RepositoryScope("hana", key)
        path = mac_test.claim_path(self.paths, scope)
        path.parent.mkdir(parents=True)
        mirror = claim_state.MacRepositoryIdentity(key, scope.name, path.name, path.stem,
                                                   claim_state.KnownMacHistoryKey(key))
        copy: claim_state.RemoteJobClaim = {
            "claim_id": "copy", "episode": "copy", "attempt": "copy", "submitting_session": "",
            "pid": os.getpid(), "proc_start": "ended-start", "what": "nextest hana", "worktree": str(self.root),
            "since": self.now.isoformat(), "copy": True, "repo_name": scope.name, "repo_key": key,
            "mac_repository": mirror.record(), "remote_host": "fixture-mac",
        }
        live = process_identity.process_start(os.getpid())
        assert isinstance(live, process_identity.Started), live
        for owner_start, status, answer in (
                ("ended-start", mac_test.LaneClaimStatus.RECOVERABLE_CLEANUP, "free"),
                (live.start, mac_test.LaneClaimStatus.HELD, "busy")):
            with self.subTest(owner_start=owner_start):
                mac_test.write_json(path, {**copy, "proc_start": owner_start})
                claim, = mac_test.read_claims(self.paths)
                self.assertIs(mac_test.claim_lane_status(self.paths, claim, scope), status)
                self.assertEqual(mac_test.free_now(self.paths, eligibility.DEFAULT_MAC_SETTINGS, self.root,
                                                   mac_scope=scope), answer)

    def write_claim(self, **changes: object) -> dict[str, object]:
        record: dict[str, object] = {
            "claim_id": "fixture-claim", "episode": "fixture-episode", "attempt": "fixture-attempt",
            "submitting_session": "holder-session",
            "pid": os.getpid(), "proc_start": "owner-start", "what": "alpha tests",
            "worktree": str(self.root), "since": "2026-10-13T12:00:00+00:00",
            "remote_host": "claim-mac", "holder_session": "holder-session", **changes,
        }
        _ = self.paths.run.write_text(json.dumps(record))
        return record

    def read_claim(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads(self.paths.run.read_text()))

    def watch_once(self) -> str:
        output = io.StringIO()
        with mock.patch.object(mac_test, "utc_now", return_value=self.now), \
             mock.patch.object(time, "sleep", side_effect=ClaimPassEnded) as sleep, redirect_stdout(output):
            try:
                self.assertEqual(mac_test.command_watch_claim(self.paths, mac_test.read_config()), 0)
            except ClaimPassEnded:
                sleep.assert_called_once_with(60)
        return output.getvalue()

    def saved_mirror_claim(self, **changes: object) -> tuple[Path, Path]:
        from scripts.mac_test import offload

        saved = claim_state.CleanupOnlyMacRepository("hana-key", "hana", "hana.json", "hana",
                                                     fence_generation="a" * 32)
        record = self.write_claim(**{
            "mac_repository": saved.record(), "repo_name": saved.mirror_name, "repo_key": saved.key,
            "mac_watch_origin": {"mirror_root": self.original_root, "machine_id": self.machine_id},
            **changes,
        })
        self.paths.claims.mkdir()
        path = self.paths.run.rename(self.paths.claims / saved.claim_file)
        identity = claim_state.ClaimIdentity(cast(str, record["claim_id"]), cast(str, record["episode"]),
                                             cast(str, record["attempt"]))
        fence = offload.start_fence_relative(identity, "mac", scope_key=saved.fence_scope_key())
        return path, self.root / fence.with_suffix(".lock")

    @contextmanager
    def watch_mirror(self, activity: mac_test.MacActivity,
                     remote: Callable[..., subprocess.CompletedProcess[str]] | None = None,
                     ) -> Generator[mock.Mock]:
        from scripts.mac_test.offload_test_commands import write_shell

        write_shell(self.root / "pgrep", '[[ $* == *"/hana("* ]] || exit 2\nexit 1\n')
        write_shell(self.root / "ioreg", f'machine_id="${{WATCH_MACHINE_ID-{self.machine_id}}}"\n'
                    + '[[ -n "$machine_id" ]] || exit 0\n'
                    + 'printf \'"IOPlatformUUID" = "%s"\\n\' "$machine_id"\n')
        write_shell(self.root / "sysctl", 'printf "%s\\n" "${WATCH_BOOT_ID:-}"\n')
        write_shell(self.root / "lsof", r'''
if [[ $* == *"-Fpn"* ]]; then
    printf 'p2345\nn%s/.local/state/mac-test/mirror/cargo-liner\n' "$HOME"
    if [[ -n ${WATCH_ACTIVE_ROOT:-} ]]; then
        printf 'p2347\nn%s/%s/hana/target\n' "$HOME" "$WATCH_ACTIVE_ROOT"
    fi
    if [[ -n ${WATCH_OPEN_MIRROR_FILE:-} ]]; then
        printf 'p2348\nn%s/other-checkout\n' "$HOME"
        if [[ $* != *"-d cwd"* ]]; then
            printf 'n%s/%s\n' "$HOME" "$WATCH_OPEN_MIRROR_FILE"
        fi
    fi
elif [[ -n ${WATCH_FENCE_GATE:-} ]]; then
    read -r reply < "$WATCH_FENCE_GATE"
elif [[ ${WATCH_FENCE_OPEN:-} == yes ]]; then
    printf 'p2346\0ccargo helper\0\n'
elif [[ -n ${WATCH_ORPHAN_PID:-} ]] && kill -0 "$WATCH_ORPHAN_PID" 2>/dev/null; then
    printf 'p%s\0cpython3.13\0\n' "$WATCH_ORPHAN_PID"
else
    exit 1
fi
''')

        def shell(arguments: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual((arguments[0], arguments[-2]), ("ssh", "claim-mac"))
            command = arguments[-1]
            if "dispatch_reconnect_end=" in command:
                result = self.run_private_shell(command, self.root)
                failure = os.environ.get("WATCH_BOOT_FAILURE")
                if failure == "slow":
                    raise subprocess.TimeoutExpired(arguments, cast(float, options["timeout"]), output=result.stdout)
                if failure == "ssh":
                    return subprocess.CompletedProcess(arguments, 255, result.stdout, "Broken pipe")
                return result
            if "dispatch_mac_id=" in command:
                _, _, _, fence, _, script, limit, machine, *boot = shlex.split(command)
                self.assertTrue(Path(bytes.fromhex(fence).decode()).is_relative_to(
                    Path(".local/state/mac-test/dispatch-fences")))
                self.assertEqual(machine, self.machine_id)
                self.assertNotIn("kill ", bytes.fromhex(script).decode())
                self.assertEqual(float(limit), options["timeout"])
                if boot and (changed := os.environ.get("WATCH_CLEANUP_BOOT")):
                    with mock.patch.dict(os.environ, {"WATCH_BOOT_ID": changed}):
                        return self.run_private_shell(command, self.root)
            return self.run_private_shell(command, self.root)

        with mock.patch.object(remote_copy_records, "remote_registry", return_value=self.root / "mirror-registry"), \
             mock.patch.dict(os.environ, {"PATH": f"{self.root}:{os.environ['PATH']}"}), \
             mock.patch.object(process_identity, "process_start", return_value=process_identity.Gone()), \
             mock.patch.object(mac_test, "check_mac_activity", return_value=activity), \
             mock.patch.object(mac_test, "send_message") as send, \
             mock.patch.object(subprocess, "run", side_effect=remote or shell) as check:
            yield check
        if not any(self.paths.claims.iterdir()):
            send.assert_called_once()
        else:
            send.assert_not_called()

    def test_a_claim_is_kept_only_after_its_owner_process_ends(self) -> None:
        started = process_identity.process_start(os.getpid())
        assert isinstance(started, process_identity.Started)
        working: claim_state.RemoteJobClaim = {"claim_id": "working", "episode": "episode", "attempt": "attempt",
            "submitting_session": "build", "pid": os.getpid(), "proc_start": started.start, "what": "test",
            "worktree": "relative", "since": "2026-11-22T12:00:00+00:00", "remote_host": "fixture-host"}
        kept: claim_state.RemoteJobClaim = {**working, "claim_id": "kept", "proc_start": started.start + "0"}
        cleanup: claim_state.RemoteJobClaim = {**working, "claim_id": "cleanup", "cleanup_pending": True}
        self.assertTrue(mac_test.run_is_kept(kept))
        self.assertFalse(mac_test.run_is_kept(working))
        self.assertTrue(mac_test.run_holds_work(cleanup))

    def test_retired_lost_claim_keeps_its_fence_until_the_mac_answers(self) -> None:
        from scripts.mac_test import eligibility, offload, offload_folder_record

        path, remote = self.saved_mirror_claim()
        claim, = claim_state.read_claims(self.paths)
        identity = claim_state.claim_identity(claim.record)
        pending = claim_state.claim_pending_start(self.paths, path, claim.record)
        pending.parent.mkdir(parents=True)
        pending.touch()
        owner = claim_state.ClaimProcessOwner(os.getpid(), "owner-start")
        self.assertFalse(claim_state.retire_lost_mac_claim(self.paths, identity, owner))
        self.assertTrue(claim_state.save_lost_mac_fence(self.paths, identity, owner))
        self.assertTrue(path.exists())
        with mock.patch.object(process_identity, "process_start", return_value=process_identity.Gone()):
            self.assertTrue(mac_test.run_is_kept(claim.record))
            self.assertTrue(claim_state.retire_lost_mac_claim(self.paths, identity, owner))
        self.assertFalse(path.exists())
        self.assertEqual(claim_state.read_claims(self.paths), ())
        saved, = claim_state.read_lost_mac_fences(self.paths)
        self.assertEqual(saved.record, claim.record)
        self.assertTrue(pending.exists())
        with mock.patch.object(mac_test, "start_claim_watcher"):
            self.assertEqual(mac_test.free_now(self.paths, eligibility.DEFAULT_MAC_SETTINGS,
                                              self.root, mac_scope=claim.scope), "busy")

        ended = offload_folder_record.LeftoversEnded()
        answer = (f"dispatch_mac_id={self.machine_id}\n"
                  + f"dispatch_start_settled={claim_state.pending_start_key(identity)}\nleftovers=0\nrc=0\n")
        with (mock.patch.object(offload, "mac_cleanup_lease"),
              mock.patch.object(offload, "read_leftovers", side_effect=(
                  offload.LeftoverObservation(offload_folder_record.LeftoverCheckFailed("fixture unreachable"), ""),
                  offload.LeftoverObservation(ended, answer))) as observe,
              mock.patch.object(eligibility, "read_connection_settings")):
            holds = mac_test.KeptFenceHolds({})
            self.assertTrue(mac_test.watch_lost_mac_fences(self.paths, (saved,), holds))
            self.assertTrue(saved.path.exists())
            self.assertTrue(pending.exists())
            self.assertFalse(mac_test.watch_lost_mac_fences(self.paths, (saved,), holds))
        self.assertEqual(observe.call_count, 2)
        relative = str(remote.relative_to(self.root).with_suffix(""))
        self.assertIn(relative.encode().hex(), cast(str, observe.call_args.args[2]))
        self.assertEqual(claim_state.read_lost_mac_fences(self.paths), ())
        self.assertFalse(pending.exists())

    def saved_lost_claim(self) -> claim_state.HeldClaim:
        """Save and retire the claim of a run that an outage ended."""
        path, _ = self.saved_mirror_claim()
        claim, = claim_state.read_claims(self.paths)
        pending = claim_state.claim_pending_start(self.paths, path, claim.record)
        pending.parent.mkdir(parents=True)
        pending.touch()
        owner = claim_state.ClaimProcessOwner(os.getpid(), "owner-start")
        identity = claim_state.claim_identity(claim.record)
        self.assertTrue(claim_state.save_lost_mac_fence(self.paths, identity, owner))
        self.assertTrue(claim_state.retire_lost_mac_claim(self.paths, identity, owner))
        saved, = claim_state.read_lost_mac_fences(self.paths)
        return saved

    def test_watcher_prints_each_new_reason_that_keeps_a_lost_claim(self) -> None:
        from scripts.copies import copies
        from scripts.mac_test import offload

        saved = self.saved_lost_claim()
        holds = mac_test.KeptFenceHolds({})
        held = mac_test.ClaimReleaseRefused("the build folder is still held")
        answers = (held, held, copies.BusyRemoteMirror("the mirror is in use"), held, mac_test.ClaimsReleased(1, ()))
        output = io.StringIO()
        with (mock.patch.object(offload, "mac_cleanup_lease"),
              mock.patch.object(mac_test, "release_exact_claims", side_effect=answers), redirect_stdout(output)):
            kept = [mac_test.claim_watch_pass(self.paths, mac_test.read_config(), holds) for _ in answers]
        self.assertEqual(kept, [True, True, True, True, False])
        name = f'claim_id={saved.record["claim_id"]} what={json.dumps(saved.record["what"])}'
        self.assertEqual(output.getvalue().splitlines(), [
            f"Lost Mac claim stays: {name} reason: the build folder is still held",
            f"Lost Mac claim stays: {name} reason: the mirror is in use",
            f"Lost Mac claim stays: {name} reason: the build folder is still held",
            f"Lost Mac claim released: {name}",
        ])

    def test_watcher_saves_the_unit_and_a_plain_reason_for_the_queue(self) -> None:
        from scripts.lint import memory_admit
        from scripts.mac_test import offload

        saved = self.saved_lost_claim()
        key = claim_state.pending_start_key(claim_state.claim_identity(saved.record))
        path = self.paths.directory / mac_test.LOST_CLAIM_REASONS
        answers = (mac_test.ClaimReleaseRefused("claim_id=fixture-claim rc=missing", plain_reason="the Mac does not answer"),
                   mac_test.ClaimReleaseRefused("the cleanup lease is busy"), mac_test.ClaimsReleased(1, ()))
        read: list[object] = []
        with (mock.patch.object(offload, "mac_cleanup_lease"),
              mock.patch.object(memory_admit, "session_units",
                                return_value={"holder-session": UnitLabels("director", unit="organon")}) as labels,
              mock.patch.object(mac_test, "release_exact_claims", side_effect=answers), redirect_stdout(io.StringIO())):
            for _ in answers:
                _ = mac_test.claim_watch_pass(self.paths, mac_test.read_config(), mac_test.KeptFenceHolds({}))
                read.append(json.loads(path.read_text()) if path.exists() else None)
        self.assertEqual(read, [{key: {"unit": "organon", "reason": "the Mac does not answer"}},
                                {key: {"unit": "organon", "reason": "the cleanup lease is busy"}}, None])
        labels.assert_called_once_with(["holder-session"])

    def interrupt_retirement(self) -> tuple[claim_state.HeldClaim, claim_state.HeldClaim]:
        path, _ = self.saved_mirror_claim()
        claim, = claim_state.read_claims(self.paths)
        pending = claim_state.claim_pending_start(self.paths, path, claim.record)
        pending.parent.mkdir(parents=True)
        pending.touch()
        owner = claim_state.ClaimProcessOwner(os.getpid(), "owner-start")
        identity = claim_state.claim_identity(claim.record)
        self.assertTrue(claim_state.save_lost_mac_fence(self.paths, identity, owner))
        unlink = Path.unlink

        def interrupt(original: Path, *, missing_ok: bool = False) -> None:
            if original == path:
                raise OSError("fixture owner exited before unlink")
            unlink(original, missing_ok=missing_ok)

        with (mock.patch.object(Path, "unlink", autospec=True, side_effect=interrupt),
              self.assertRaisesRegex(OSError, "fixture owner exited before unlink")):
            _ = claim_state.retire_lost_mac_claim(self.paths, identity, owner)
        saved, = claim_state.read_lost_mac_fences(self.paths)
        return claim, saved

    def test_next_claim_lock_completes_an_interrupted_retirement(self) -> None:
        claim, saved = self.interrupt_retirement()
        path = claim.path
        pending = claim_state.claim_pending_start(self.paths, path, claim.record)
        self.try_interrupted_claim(claim)
        self.assertTrue(path.exists())
        with mock.patch.object(process_identity, "process_start", return_value=process_identity.Gone()):
            self.try_interrupted_claim(claim)
        self.assertFalse(path.exists())
        self.assertEqual(claim_state.read_claims(self.paths), ())
        self.assertEqual(claim_state.read_lost_mac_fences(self.paths), (saved,))
        self.assertTrue(pending.exists())

    def try_interrupted_claim(self, claim: claim_state.HeldClaim) -> None:
        args = mac_test.CliArguments()
        args.pid, args.worktree = os.getpid(), str(self.root)
        with mock.patch.object(mac_test, "start_claim_watcher"), claim_state.locked(self.paths.lock):
            self.assertIsInstance(mac_test.claim_once(args, self.paths, claim.scope,
                session=claim_state.submitting_session(claim_state.CALLING_SESSION)), mac_test.ClaimBusy)

    def test_retirement_recovery_keeps_updated_transfers(self) -> None:
        claim, saved = self.interrupt_retirement()
        transfers = [{"operation": "ssh_cleanup", "sent_bytes": 20, "received_bytes": 5, "complete": True}]
        with claim_state.locked(self.paths.lock):
            mac_test.write_json(claim.path, {**claim.record, "transfers": transfers})
        with mock.patch.object(process_identity, "process_start", return_value=process_identity.Gone()):
            self.try_interrupted_claim(claim)
        recovered, = claim_state.read_lost_mac_fences(self.paths)
        self.assertEqual(recovered.path, saved.path)
        self.assertEqual(recovered.record.get("transfers"), transfers)
        self.assertFalse(claim.path.exists())

    def test_floor_query_leaves_interrupted_retirement_for_a_writer(self) -> None:
        from scripts.mac_test import floor_claims

        claim, saved = self.interrupt_retirement()
        output = io.StringIO()
        with (mock.patch.object(process_identity, "process_start", return_value=process_identity.Gone()),
              mock.patch.object(mac_test, "state_paths", return_value=self.paths),
              mock.patch.object(remote_copy_records, "held_remote_mirrors", return_value=()), redirect_stdout(output)):
            self.assertEqual(floor_claims.serve(), 0)
        self.assertEqual(cast(object, json.loads(output.getvalue())), {
            "repositories": ["hana"], "mirrors": [],
            "holders": {"hana": {"session": "holder-session", "what": "alpha tests"}},
            "worktrees": [{"path": str(self.root), "session": "holder-session", "what": "alpha tests"}] * 2})
        self.assertEqual(claim_state.read_claims(self.paths), (claim,))
        self.assertEqual(claim_state.read_lost_mac_fences(self.paths), (saved,))
        with (mock.patch.object(process_identity, "process_start", return_value=process_identity.Gone()),
              mock.patch.object(mac_test, "print_switch_without_block"), redirect_stdout(io.StringIO())):
            self.assertEqual(mac_test.command_status(self.paths, mac_test.read_config()), 0)
        self.assertEqual(claim_state.read_claims(self.paths), (claim,))
        self.assertEqual(claim_state.read_lost_mac_fences(self.paths), (saved,))

    def test_saved_fence_starts_the_watcher_when_it_blocks_admission(self) -> None:
        from scripts.mac_test import eligibility

        path, _ = self.saved_mirror_claim()
        claim, = claim_state.read_claims(self.paths)
        pending = claim_state.claim_pending_start(self.paths, path, claim.record)
        pending.parent.mkdir(parents=True)
        pending.touch()
        owner = claim_state.ClaimProcessOwner(os.getpid(), "owner-start")
        identity = claim_state.claim_identity(claim.record)
        self.assertTrue(claim_state.save_lost_mac_fence(self.paths, identity, owner))
        self.assertTrue(claim_state.retire_lost_mac_claim(self.paths, identity, owner))

        args = mac_test.CliArguments()
        args.pid, args.worktree = os.getpid(), str(self.root)
        saved = claim_state.saved_mac_repository(claim.record)
        assert isinstance(saved, claim_state.MacMirrorIdentity)
        with mock.patch.object(mac_test, "start_claim_watcher") as start:
            self.assertEqual(mac_test.free_now(self.paths, eligibility.DEFAULT_MAC_SETTINGS,
                                              self.root, mac_scope=claim.scope), "busy")
            start.assert_not_called()
            self.assertEqual(mac_test.free_now(self.paths, eligibility.DEFAULT_MAC_SETTINGS, self.root,
                                              mac_scope=claim.scope, recover_mac_backoff=True), "busy")
            with claim_state.locked(self.paths.lock):
                result = mac_test.claim_once(args, self.paths, claim.scope,
                                             session=claim_state.submitting_session(claim_state.CALLING_SESSION),
                                             mac_repository=saved)
            self.assertEqual(result, mac_test.ClaimBusy(claim.record))
        self.assertEqual(start.call_args_list, [mock.call(self.paths), mock.call(self.paths)])

    def test_floor_reader_protects_a_retired_mirror_until_reconciliation(self) -> None:
        from scripts.mac_test import eligibility, floor_claims, offload, offload_folder_record

        path, _ = self.saved_mirror_claim()
        claim, = claim_state.read_claims(self.paths)
        identity = claim_state.claim_identity(claim.record)
        pending = claim_state.claim_pending_start(self.paths, path, claim.record)
        pending.parent.mkdir(parents=True)
        pending.touch()
        owner = claim_state.ClaimProcessOwner(os.getpid(), "owner-start")
        self.assertTrue(claim_state.save_lost_mac_fence(self.paths, identity, owner))
        self.assertTrue(claim_state.retire_lost_mac_claim(self.paths, identity, owner))
        self.assertEqual(claim_state.read_claims(self.paths), ())

        def fences_under_lock(paths: claim_state.StatePaths) -> tuple[claim_state.HeldClaim, ...]:
            with self.assertRaises(BlockingIOError):
                with claim_state.locked(paths.lock, wait=False):
                    self.fail("The floor reader released the claim lock before reading fences")
            return claim_state.read_lost_mac_fences(paths)

        def reply() -> object:
            output = io.StringIO()
            with (mock.patch.object(mac_test, "state_paths", return_value=self.paths),
                  mock.patch.object(mac_test, "read_lost_mac_fences", side_effect=fences_under_lock),
                  mock.patch.object(remote_copy_records, "held_remote_mirrors", return_value=()), redirect_stdout(output)):
                self.assertEqual(floor_claims.serve(), 0)
            return cast(object, json.loads(output.getvalue()))

        self.assertEqual(reply(), {"repositories": ["hana"], "mirrors": [],
                                   "holders": {"hana": {"session": "holder-session", "what": "alpha tests"}},
                                   "worktrees": [{"path": str(self.root), "session": "holder-session",
                                                  "what": "alpha tests"}]})
        observed = (f"dispatch_mac_id={self.machine_id}\n"
                    + f"dispatch_start_settled={claim_state.pending_start_key(identity)}\nleftovers=0\nrc=0\n")
        with (mock.patch.object(offload, "mac_cleanup_lease"),
              mock.patch.object(eligibility, "read_connection_settings"),
              mock.patch.object(offload, "read_leftovers",
                                return_value=offload.LeftoverObservation(offload_folder_record.LeftoversEnded(), observed))):
            self.assertFalse(mac_test.claim_watch_pass(self.paths, mac_test.read_config()))
        self.assertEqual(reply(), {"repositories": [], "mirrors": []})

    def test_lost_report_cannot_retire_a_claim_with_a_new_owner(self) -> None:
        path, _ = self.saved_mirror_claim()
        claim, = claim_state.read_claims(self.paths)
        pending = claim_state.claim_pending_start(self.paths, path, claim.record)
        pending.parent.mkdir(parents=True)
        pending.touch()
        owner = claim_state.ClaimProcessOwner(os.getpid(), "owner-start")
        identity = claim_state.claim_identity(claim.record)
        self.assertTrue(claim_state.save_lost_mac_fence(self.paths, identity, owner))
        saved, = claim_state.read_lost_mac_fences(self.paths)
        assert "remote_host" in claim.record
        replacement = claim_state.HeldClaim(claim.scope, path, {**claim.record, "proc_start": "new-start"})
        mac_test.write_json(path, replacement.record)
        self.assertFalse(claim_state.save_lost_mac_fence(self.paths, identity, owner))
        self.assertFalse(claim_state.retire_lost_mac_claim(self.paths, identity, owner))
        self.assertEqual(claim_state.read_claims(self.paths), (replacement,))
        self.assertEqual(claim_state.read_lost_mac_fences(self.paths), (saved,))
        self.assertTrue(pending.exists())

    def test_kept_mirror_claim_releases_while_another_repository_runs(self) -> None:
        path, fence = self.saved_mirror_claim()
        fence.parent.mkdir(parents=True)
        fence.touch()
        with self.watch_mirror(mac_test.MacActive(2, 2)) as check:
            output = self.watch_once()
        self.assertFalse(path.exists())
        self.assertFalse(fence.exists())
        self.assertIn("the run left its mirror", output)
        check.assert_called_once()

    def test_mac_probe_saves_the_origin_with_the_exact_claim(self) -> None:
        from scripts.mac_test import eligibility, offload
        from scripts.mac_test.mirror_root import MacMirrorRoot

        path, fence = self.saved_mirror_claim(remote_host="config-mac", mac_watch_origin=None)
        record = mac_test.read_run(path)
        assert isinstance(record, dict)
        controller = offload.ProcessController()
        controller.claim_identity = claim_state.claim_identity(record)
        controller.mac_repository = claim_state.saved_mac_repository(record)
        controller.claim_scope_key = claim_state.claim_fence_scope_key(path, record)
        settings = eligibility.probe_settings(conf.read("mac_test"))
        response = offload.CommandOutput(0, "free_gib=120\nhost=fixture\nrc=0\n"
                                         + f"dispatch_mac_id={self.machine_id}\n", "")
        root = MacMirrorRoot(self.original_root)
        token = offload.offload_mirror_root.set(root)
        try:
            with mock.patch.object(controller, "capture", return_value=response) as capture:
                probe = offload.probe_mac(controller, settings, eligibility.KnownRepository("hana"))
        finally:
            offload.offload_mirror_root.reset(token)
        self.assertIsInstance(probe, offload.ProbeSnapshot)
        capture.assert_called_once()
        command = cast(list[str], capture.call_args.args[0])[-1]
        self.assertIn("IOPlatformUUID", command)
        self.assertIn(fence.relative_to(self.root).with_suffix("").as_posix().encode().hex(), command)
        saved = mac_test.read_run(path)
        assert isinstance(saved, dict) and "remote_host" in saved
        self.assertEqual(saved.get("mac_watch_origin"), {"mirror_root": root.relative, "machine_id": self.machine_id})

    def test_kept_mirror_claim_checks_its_saved_root_after_config_changes(self) -> None:
        from scripts.copies import copies

        path, fence = self.saved_mirror_claim()
        fence.parent.mkdir(parents=True)
        fence.touch()
        _ = write_config_fixture(self.root / "mac_test.conf",
                                  "host=config-mac\nmirror_root=~/.new/mirrors\nclaim_idle_minutes=15\n")
        with mock.patch.dict(os.environ, {"WATCH_ACTIVE_ROOT": self.original_root}), \
             mock.patch.object(copies, "remote_lease", wraps=copies.remote_lease) as lease, \
             self.watch_mirror(mac_test.MacActive(2, 2)) as check:
            _ = self.watch_once()
        self.assertEqual(lease.call_args, mock.call(remote_copy_records.RemoteMirror(
            "", copies.SelectedRepository("hana"), "claim-mac", self.original_root + "/hana", "")))
        self.assertTrue(path.exists())
        self.assertTrue(fence.exists())
        check.assert_called_once()
        with self.watch_mirror(mac_test.MacActive(2, 2)):
            _ = self.watch_once()
        self.assertFalse(path.exists())
        self.assertFalse(fence.exists())

    def test_replacement_mac_cannot_settle_a_copied_fence_early(self) -> None:
        path, fence = self.saved_mirror_claim()
        fence.parent.mkdir(parents=True)
        fence.touch()
        replacement = {"WATCH_MACHINE_ID": "11111111-2222-3333-4444-aaaaaaaaaaaa"}
        with mock.patch.dict(os.environ, replacement), self.watch_mirror(mac_test.MacIdle()) as check:
            _ = self.watch_once()
        self.assertTrue(path.exists())
        self.assertTrue(fence.exists())
        check.assert_called_once()
        record = cast(dict[str, object], json.loads(path.read_text()))
        _ = path.write_text(json.dumps({**record, "idle_since": mac_test.timestamp(self.now - timedelta(minutes=15))}))
        with mock.patch.dict(os.environ, replacement), self.watch_mirror(mac_test.MacIdle()):
            output = self.watch_once()
        self.assertFalse(path.exists())
        self.assertTrue(fence.exists())
        self.assertIn("nothing ran on the Mac for 15 minutes", output)

    def test_missing_remote_uuid_uses_the_idle_rule(self) -> None:
        path, fence = self.saved_mirror_claim()
        fence.parent.mkdir(parents=True)
        fence.touch()
        with mock.patch.dict(os.environ, {"WATCH_MACHINE_ID": ""}), self.watch_mirror(mac_test.MacIdle()) as check:
            _ = self.watch_once()
        self.assertTrue(path.exists())
        self.assertTrue(fence.exists())
        check.assert_called_once()
        expired = mac_test.timestamp(self.now - timedelta(minutes=15))
        record = cast(dict[str, object], json.loads(path.read_text()))
        _ = path.write_text(json.dumps({**record, "idle_since": expired}))
        with mock.patch.dict(os.environ, {"WATCH_MACHINE_ID": ""}), self.watch_mirror(mac_test.MacIdle()) as check:
            output = self.watch_once()
        self.assertFalse(path.exists())
        self.assertTrue(fence.exists())
        self.assertIn("nothing ran on the Mac for 15 minutes", output)
        check.assert_called_once()

    def test_kept_claim_without_saved_origin_uses_the_idle_rule(self) -> None:
        for origin in (None, {"mirror_root": self.original_root}, {"machine_id": self.machine_id}):
            with self.subTest(origin=origin):
                path, fence = self.saved_mirror_claim(mac_watch_origin=origin)
                fence.parent.mkdir(parents=True, exist_ok=True)
                fence.touch()
                with self.watch_mirror(mac_test.MacIdle()) as check:
                    _ = self.watch_once()
                self.assertTrue(path.exists())
                self.assertTrue(fence.exists())
                check.assert_not_called()
                record = cast(dict[str, object], json.loads(path.read_text()))
                _ = path.write_text(json.dumps({**record, "idle_since": mac_test.timestamp(self.now - timedelta(minutes=15))}))
                with self.watch_mirror(mac_test.MacIdle()) as check:
                    output = self.watch_once()
                self.assertFalse(path.exists())
                self.assertIn("nothing ran on the Mac for 15 minutes", output)
                check.assert_not_called()
                self.paths.claims.rmdir()

        _ = write_config_fixture(self.root / "mac_test.conf",
                                 "host=config-mac\nmirror_root=~/.new/mirrors\nclaim_idle_minutes=15\n")
        known = {"mirror_root": self.original_root, "machine_id": self.machine_id}
        for origin, active_root, released in ((known, "", True), (known, self.original_root, False),
                                               (None, self.original_root, False)):
            with self.subTest(returned_origin=origin, active_root=active_root):
                path, fence = self.saved_mirror_claim(mac_watch_origin=origin, cleanup_pending=True,
                                                      cleanup_given_back=True)
                fence.parent.mkdir(parents=True, exist_ok=True)
                fence.touch()
                with mock.patch.dict(os.environ, {"WATCH_ACTIVE_ROOT": active_root}), \
                     self.watch_mirror(mac_test.MacIdle()) as check:
                    output = self.watch_once()
                self.assertEqual(path.exists(), not released, output)
                self.assertEqual(fence.exists(), not released, output)
                if origin is None:
                    check.assert_not_called()
                    record = cast(dict[str, object], json.loads(path.read_text()))
                    expired = mac_test.timestamp(self.now - timedelta(minutes=15))
                    _ = path.write_text(json.dumps({**record, "idle_since": expired}))
                    with self.watch_mirror(mac_test.MacIdle()) as check:
                        output = self.watch_once()
                    self.assertFalse(path.exists())
                    self.assertIn("nothing ran on the Mac for 15 minutes", output)
                    check.assert_not_called()
                else:
                    check.assert_called_once()
                path.unlink(missing_ok=True)
                fence.unlink(missing_ok=True)
                self.paths.claims.rmdir()

    def test_returned_claim_with_saved_origin_releases_on_the_next_pass(self) -> None:
        path, fence = self.saved_mirror_claim(cleanup_pending=True, cleanup_previous_pid=41,
                                              cleanup_previous_proc_start="ended-owner")
        fence.parent.mkdir(parents=True, exist_ok=True)
        fence.touch()
        args = mac_test.CliArguments()
        args.pid = os.getpid()
        args.claim_id, args.episode, args.attempt = "fixture-claim", "fixture-episode", "fixture-attempt"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(mac_test.command_give_back(args, self.paths), 0)
        with self.watch_mirror(mac_test.MacIdle()) as check:
            output = self.watch_once()
            check.assert_called_once()
        self.assertFalse(path.exists())
        self.assertIn("the run left its mirror", output)

    def test_kept_mirror_claim_stays_while_the_start_fence_is_held(self) -> None:
        expired = mac_test.timestamp(self.now - timedelta(minutes=15))
        path, fence = self.saved_mirror_claim(idle_since=expired, work_idle_since=expired)
        fence.parent.mkdir(parents=True)
        with fence.open("w") as holder, self.watch_mirror(mac_test.MacIdle()) as check:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            _ = self.watch_once()
        self.assertTrue(path.exists())
        self.assertTrue(fence.exists())
        check.assert_called_once()
        with mock.patch.dict(os.environ, {"WATCH_FENCE_OPEN": "yes"}), \
             self.watch_mirror(mac_test.MacIdle()) as check:
            _ = self.watch_once()
        self.assertTrue(path.exists())
        self.assertTrue(fence.exists())
        check.assert_called_once()

    def test_held_fence_diagnostic_uses_the_leftover_timeout(self) -> None:
        path, fence = self.saved_mirror_claim()
        fence.parent.mkdir(parents=True)
        gate = self.root / "lsof-gate"
        os.mkfifo(gate)
        _ = write_config_fixture(self.root / "mac_test.conf",
                                  "host=config-mac\nleftover_timeout_s=1\nclaim_idle_minutes=15\n")
        with fence.open("w") as holder, mock.patch.dict(os.environ, {"WATCH_FENCE_GATE": str(gate)}), \
             self.watch_mirror(mac_test.MacIdle()) as check:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            output = self.watch_once()
        self.assertIn("the remote start fence is held; the holder check gave no answer", output)
        self.assertTrue(path.exists())
        self.assertTrue(fence.exists())
        check.assert_called_once()

    def test_a_missing_fence_uses_the_mac_idle_rule(self) -> None:
        path, fence = self.saved_mirror_claim()
        fence.parent.mkdir(parents=True)
        other = fence.with_name(f"{fence.stem[:-32]}{'b' * 32}.lock")
        other.touch()
        with self.watch_mirror(mac_test.MacActive(2, 2)) as check:
            _ = self.watch_once()
        self.assertTrue(path.exists())
        self.assertFalse(fence.exists())
        check.assert_called_once()
        expired = mac_test.timestamp(self.now - timedelta(minutes=15))
        record = cast(dict[str, object], json.loads(path.read_text()))
        _ = path.write_text(json.dumps({**record, "idle_since": expired}))
        with self.watch_mirror(mac_test.MacIdle()) as check:
            output = self.watch_once()
        self.assertFalse(path.exists())
        self.assertTrue(other.exists())
        self.assertIn("nothing ran on the Mac for 15 minutes", output)
        check.assert_called_once()

    def test_a_missing_fence_of_an_ended_owner_releases_the_claim_while_the_mac_is_active(self) -> None:
        # The Dec 18 state (L3119): the owner ended, its start fence was missing, and other runs kept the Mac active.
        path, fence = self.saved_mirror_claim(claim_id="3285932d10125a23958c23c6f124f144", pid=149058,
                                              what="clippy cargo-berth")
        fence.parent.mkdir(parents=True)
        _ = write_config_fixture(self.root / "mac_test.conf",
                                  "host=config-mac\nclaim_idle_minutes=15\nclaim_poll_seconds=60\nkept_run_cleanup_minutes=30\n")
        times = [self.now, self.now + timedelta(minutes=29), self.now + timedelta(minutes=31)]
        kept: list[bool] = []

        def next_pass(_seconds: float) -> None:
            kept.append(path.exists())
            if len(times) == 1:
                raise ClaimPassEnded
            _ = times.pop(0)

        output = io.StringIO()
        with self.watch_mirror(mac_test.MacActive(2, 2)), \
             mock.patch.object(mac_test, "utc_now", side_effect=lambda: times[0]), \
             mock.patch.object(time, "sleep", side_effect=next_pass), redirect_stdout(output):
            self.assertEqual(mac_test.command_watch_claim(self.paths, mac_test.read_config()), 0)
        self.assertEqual(kept, [True, True])
        self.assertFalse(path.exists())
        self.assertIn("its run ended and left nothing on the Mac for 30 minutes", output.getvalue())

    def test_kept_claim_releases_only_after_confirmed_boot_change_and_exact_cleanup(self) -> None:
        from scripts.mac_test import eligibility
        from scripts.mac_test.offload_test_commands import install_saved_folder_recovery

        first = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        second = "aaaaaaaa-bbbb-cccc-dddd-ffffffffffff"
        other_machine = "11111111-2222-3333-4444-aaaaaaaaaaaa"
        install_saved_folder_recovery(self.root)
        original_state = self.paths
        for case, boot, overrides, released in (
            ("restart", second, {}, True),
            ("restart with a saved fence", second, {}, True),
            ("same boot", first, {}, False),
            ("same boot with backoff", first, {}, False),
            ("restart with backoff", second, {}, False),
            ("restart with live mirror work", second, {"WATCH_ACTIVE_ROOT": self.original_root}, False),
            ("restart with an open mirror file", second,
             {"WATCH_OPEN_MIRROR_FILE": f"{self.original_root}/hana/target/active"}, False),
            ("slow reply", second, {"WATCH_BOOT_FAILURE": "slow"}, False),
            ("SSH failure", second, {"WATCH_BOOT_FAILURE": "ssh"}, False),
            ("different hardware", second, {"WATCH_MACHINE_ID": other_machine}, False),
            ("missing boot", "", {}, False),
            ("different host", second, {}, False),
            ("legacy", second, {}, False),
            ("boot changed before cleanup", second, {"WATCH_CLEANUP_BOOT": first}, False),
            ("fence held on new boot", second, {}, False),
        ):
            with self.subTest(case=case):
                self.paths = mac_test.StatePaths(original_state.directory / case)
                self.paths.directory.mkdir()
                host = "other-mac" if case == "different host" else "claim-mac"
                _ = write_config_fixture(self.root / "mac_test.conf", f"host={host}\nclaim_idle_minutes=15\n")
                origin = {"mirror_root": self.original_root, "machine_id": self.machine_id}
                if case != "legacy":
                    origin["boot_session_uuid"] = first
                path, fence = self.saved_mirror_claim(claim_id=case, mac_watch_origin=origin)
                claim, = claim_state.read_claims(self.paths)
                identity = claim_state.claim_identity(claim.record)
                pending = claim_state.claim_pending_start(self.paths, path, claim.record)
                pending.parent.mkdir(parents=True)
                key = claim_state.pending_start_key(identity)
                _ = pending.write_text(key)
                fence.parent.mkdir(parents=True, exist_ok=True)
                folder = fence.with_suffix(".folder")
                checkout = self.root / "old-checkout"
                saved_folder = released or case in (
                    "boot changed before cleanup", "fence held on new boot", "restart with live mirror work",
                )
                if saved_folder:
                    _ = folder.write_text(str(checkout) + "\n")
                if case == "restart with a saved fence":
                    fence.touch()
                verdict = fence.with_suffix(".verdict")
                report = f"dispatch_mac_verdict={key} mac_exit=42\n"
                _ = verdict.write_text(report)
                unrelated = fence.with_name("current-boot.lock")
                activity = (mac_test.ActivityCheckFailed("the Mac did not answer the activity check")
                            if case == "restart with a saved fence" else mac_test.MacActive(2, 2))
                with unrelated.open("w") as held, mock.patch.dict(os.environ, {
                    "MAC_TEST_STATE_DIR": str(self.paths.directory), "WATCH_BOOT_ID": boot, **overrides,
                }), self.watch_mirror(activity) as check, ExitStack() as locks:
                    fcntl.flock(held, fcntl.LOCK_EX)
                    if case in ("fence held on new boot", "restart with backoff"):
                        old_lock = locks.enter_context(fence.open("w"))
                        fcntl.flock(old_lock, fcntl.LOCK_EX)
                    active_backoff = case in ("same boot with backoff", "restart with backoff")
                    if active_backoff:
                        backoff = eligibility.backoff_path()
                        backoff.parent.mkdir(parents=True, exist_ok=True)
                        _ = backoff.write_text(f"{time.time() + 3600}\n")
                    output = self.watch_once()
                    if active_backoff:
                        self.assertIsInstance(eligibility.read_backoff(time.time()), eligibility.ActiveBackoff)
                    self.assertEqual(bool(claim_state.read_claims(self.paths)), not released, output)
                    remaining = {entry.name for entry in fence.parent.iterdir()}
                    self.assertEqual(folder.name in remaining, saved_folder and not released)
                    self.assertEqual(pending.name in {entry.name for entry in pending.parent.iterdir()}, not released)
                    self.assertEqual(verdict.read_text(), report)
                    self.assertIn(unrelated.name, remaining)
                    if released:
                        self.assertIn("the Mac restarted", output)
                        self.assertNotIn(fence.name, remaining)
                    calls = [cast(list[str], call.args[0])[-1] for call in check.call_args_list]
                    self.assertEqual(sum("dispatch_reconnect_end=" in command for command in calls),
                                     int(case not in ("different host", "legacy")))
                if case in ("legacy", "same boot"):
                    record = mac_test.read_run(path)
                    assert not isinstance(record, mac_test.NoRun)
                    mac_test.write_json(path, {**record,
                        "idle_since": mac_test.timestamp(self.now - timedelta(minutes=15))})
                    with mock.patch.dict(os.environ, {"WATCH_BOOT_ID": boot}), self.watch_mirror(mac_test.MacIdle()):
                        output = self.watch_once()
                    self.assertEqual(claim_state.read_claims(self.paths), ())
                    self.assertIn("nothing ran on the Mac", output)

    def test_kept_mirror_claim_stays_when_the_check_gives_no_answer(self) -> None:
        expired = mac_test.timestamp(self.now - timedelta(minutes=15))
        path, fence = self.saved_mirror_claim(idle_since=expired, work_idle_since=expired)
        fence.parent.mkdir(parents=True)
        fence.touch()
        for status, output, expected in (
            (255, "", 'detail="SSH cleanup exited with status 255"'),
            (0, "leftovers=0\nrc=0\n", "result=LeftoversEnded leftovers=0 rc=0"),
        ):
            with self.subTest(status=status), self.watch_mirror(mac_test.MacIdle(), remote=lambda *args, **kwargs:
                    subprocess.CompletedProcess(args, status, output, "")) as check:
                diagnostic = self.watch_once()
                self.assertIn(expected, diagnostic)
            self.assertTrue(path.exists())
            self.assertTrue(fence.exists())
            check.assert_called_once()

        def timed_out(*_args: object, **_options: object) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(["ssh"], 1)

        with self.watch_mirror(mac_test.MacIdle(), remote=timed_out) as check:
            diagnostic = self.watch_once()
        self.assertTrue(path.exists())
        self.assertTrue(fence.exists())
        self.assertIn('detail="SSH leftover check timed out', diagnostic)
        check.assert_called_once()

    def test_kept_mirror_claim_reports_the_exact_check_reply(self) -> None:
        expired = mac_test.timestamp(self.now - timedelta(minutes=15))
        path, fence = self.saved_mirror_claim(pid=4317, cleanup_pending=True, idle_since=expired)
        fence.parent.mkdir(parents=True)
        fence.touch()
        reply = subprocess.CompletedProcess(["ssh"], 1,
            f"dispatch_mac_id={self.machine_id}\nleftovers=1\nrc=0\n", "remote work still holds the mirror\n")
        with self.watch_mirror(mac_test.MacIdle(), remote=lambda *_args, **_options: reply) as check:
            output = self.watch_once()
        self.assertTrue(path.exists())
        self.assertTrue(fence.exists())
        check.assert_called_once()
        self.assertEqual(output, "Mac claim mirror check kept the claim: claim_id=fixture-claim pid=4317 "
                         + 'what="alpha tests" result=LeftoverCheckFailed leftovers=1 rc=0 '
                         + 'detail="remote work still holds the mirror"\n')

        claim, = claim_state.read_claims(self.paths)
        key = claim_state.pending_start_key(claim_state.claim_identity(claim.record))
        for stdout, expected in (
            (reply.stdout, "result=LeftoversRemain leftovers=1 rc=0 count=1"),
            (f"dispatch_mac_id={self.machine_id}\ndispatch_start_pending={key}\nleftovers=1\nrc=0\n",
             'result=LeftoversRemain leftovers=1 rc=0 count=1 fence="the remote start fence is held"'),
        ):
            with self.subTest(stdout=stdout):
                reply = subprocess.CompletedProcess(["ssh"], 0, stdout, "")
                with self.watch_mirror(mac_test.MacIdle(), remote=lambda *_args, **_options: reply) as check:
                    output = self.watch_once()
                self.assertTrue(path.exists())
                self.assertTrue(fence.exists())
                check.assert_called_once()
                self.assertIn(expected, output)

    def start_orphan_fence_holder(self, fence: Path) -> int:
        """Start a process that holds the start fence like the Mac tree of a stopped run, with no parent to wait for it."""
        code = (
            "import fcntl, os, time\n"
            "if os.fork():\n"
            "    os._exit(0)\n"
            "fcntl.flock(8, fcntl.LOCK_EX)\n"
            "os.write(9, str(os.getpid()).encode())\n"
            "os.close(9)\n"
            "time.sleep(600)\n"
        )
        ready, writer = os.pipe()
        launcher = os.posix_spawn(sys.executable, [sys.executable, "-c", code], dict(os.environ), file_actions=[
            (os.POSIX_SPAWN_OPEN, 8, str(fence), os.O_RDONLY, 0),
            (os.POSIX_SPAWN_DUP2, writer, 9),
            (os.POSIX_SPAWN_CLOSE, ready),
        ])
        os.close(writer)
        _ = os.waitpid(launcher, 0)
        with os.fdopen(ready, "rb") as reply:
            pid = int(reply.read())

        def end_orphan() -> None:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        self.addCleanup(end_orphan)
        return pid

    def test_watcher_reexecutes_itself_when_the_source_revision_changes(self) -> None:
        revisions = iter(["old", "old", "new"])
        with mock.patch.object(mac_test, "source_revision", side_effect=lambda: next(revisions)), \
             mock.patch.object(mac_test, "claim_watch_pass", return_value=True) as passes, \
             mock.patch.object(time, "sleep", side_effect=[None, None, ClaimPassEnded]), \
             mock.patch.object(os, "execv", side_effect=ClaimPassEnded) as execv:
            with self.assertRaises(ClaimPassEnded):
                _ = mac_test.command_watch_claim(self.paths, mac_test.read_config())
            # The new process must find the watcher lock free.
            with mac_test.lock_if_available(self.paths.claim_watch_lock) as acquired:
                self.assertTrue(acquired)
        self.assertEqual(passes.call_count, 2)
        execv.assert_called_once_with(sys.executable, sys.orig_argv)

    def test_watcher_ends_the_orphan_fence_holders_of_an_ended_owner(self) -> None:
        # The Dec 1 state: the owner on natedev ended, and its Mac process tree kept the start fence for hours.
        path, fence = self.saved_mirror_claim(claim_id="79fd058d5d0b5cb197d2bfdc01cc9998", pid=1243154,
                                              what="clippy cargo-berth")
        fence.parent.mkdir(parents=True)
        fence.touch()
        _ = write_config_fixture(self.root / "mac_test.conf",
                                  "host=config-mac\nclaim_idle_minutes=15\nclaim_poll_seconds=60\nkept_run_cleanup_minutes=30\n")
        orphan = self.start_orphan_fence_holder(fence)
        times = [self.now, self.now + timedelta(minutes=31), self.now + timedelta(minutes=32)]

        def next_pass(_seconds: float) -> None:
            if len(times) == 1:
                raise ClaimPassEnded
            _ = times.pop(0)

        output = io.StringIO()
        with mock.patch.dict(os.environ, {"WATCH_ORPHAN_PID": str(orphan)}), \
             self.watch_mirror(mac_test.MacActive(5, 5)), \
             mock.patch.object(mac_test, "utc_now", side_effect=lambda: times[0]), \
             mock.patch.object(time, "sleep", side_effect=next_pass), redirect_stdout(output):
            self.assertEqual(mac_test.command_watch_claim(self.paths, mac_test.read_config()), 0)
        kept = ("Mac claim mirror check kept the claim: claim_id=79fd058d5d0b5cb197d2bfdc01cc9998 pid=1243154 "
                + 'what="clippy cargo-berth" result=LeftoverCheckFailed leftovers=missing rc=missing '
                + 'detail="the leftover check answer could not be read" '
                + f'fence="the remote start fence is held by {orphan} python3.13"')
        lines = output.getvalue().splitlines()
        self.assertEqual(lines[:3], [
            kept, kept,
            "Mac claim watcher ended the start fence holders of an ended owner: "
            + 'claim_id=79fd058d5d0b5cb197d2bfdc01cc9998 pid=1243154 what="clippy cargo-berth" held_minutes=31 '
            + f'signalled="TERM {orphan} python3.13" result=LeftoversEnded',
        ])
        self.assertIn("the run left its mirror", lines[3])
        self.assertFalse(path.exists())
        self.assertFalse(fence.exists())
        with self.assertRaises(ProcessLookupError):
            os.kill(orphan, 0)

    def test_kept_mirror_diagnostic_redacts_and_limits_the_detail(self) -> None:
        credential = "AK" + "IA" + "0123456789ABCDEF"  # Split so the id scan finds no literal.
        path, fence = self.saved_mirror_claim(what=f"copy {credential}")
        fence.parent.mkdir(parents=True)
        fence.touch()
        reply = subprocess.CompletedProcess(["ssh"], 1,
            f"dispatch_mac_id={self.machine_id}\nleftovers={credential}\nrc=0\n",
            f"lookup failed for {credential}\n" + "x" * 160)
        with self.watch_mirror(mac_test.MacIdle(), remote=lambda *_args, **_options: reply):
            output = self.watch_once()
        self.assertTrue(path.exists())
        self.assertTrue(fence.exists())
        self.assertEqual(len(output.splitlines()), 1)
        self.assertIn('what="copy [redacted]"', output)
        self.assertIn("leftovers=invalid rc=0", output)
        self.assertIn('detail="lookup failed for [redacted] ', output)
        self.assertTrue(output.endswith('..."\n'))
        self.assertNotIn(credential, output)

    def test_active_pass_clears_idle_since_with_state_lock_released(self) -> None:
        record = self.write_claim(idle_since="2026-10-13T12:00:00+00:00")

        def check(config: mac_test.MacTestConfig, host: str) -> mac_test.MacActive:
            self.assertEqual(host, "claim-mac")
            self.assertEqual(config.claim_idle_minutes, 15)
            with self.paths.lock.open("a+") as state_lock:
                fcntl.flock(state_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(state_lock.fileno(), fcntl.LOCK_UN)
            return mac_test.MacActive(3, 3)

        with mock.patch.object(mac_test, "check_mac_activity", side_effect=check) as activity, \
             mock.patch.object(mac_test, "send_message") as send:
            _ = self.watch_once()
        activity.assert_called_once()
        send.assert_not_called()
        _ = record.pop("idle_since")
        self.assertEqual(self.read_claim(), record)

        with self.subTest(activity_bytes=True):
            _ = self.write_claim(idle_since="2026-10-13T12:00:00+00:00")
            with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                    ["ssh"], 0, stdout=b"active=3\nwork=3\nrc=0\n", stderr=b"")):
                _ = self.watch_once()
            current = self.read_claim()
            transfers = cast(list[dict[str, object]], current["transfers"])
            self.assertEqual(transfers, [{"operation": "ssh_activity",
                "sent_bytes": len(mac_test.mac_activity_script().encode()),
                "received_bytes": len("active=3\nwork=3\nrc=0\n".encode()), "complete": True}])
            args = mac_test.CliArguments()
            args.pid = os.getpid()
            args.claim_id = "fixture-claim"
            args.episode = "fixture-episode"
            args.attempt = "fixture-attempt"
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(mac_test.command_release(args, self.paths), 0)
            self.assertEqual(output.getvalue(), "copy_bytes=" + json.dumps(transfers) + "\n")

    def test_parked_app_sets_work_idle_without_releasing_claim_and_test_clears_it(self) -> None:
        record = self.write_claim(idle_since="2026-10-13T12:00:00+00:00")
        with mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacActive(1, 0)), \
             mock.patch.object(mac_test, "send_message") as send:
            _ = self.watch_once()
            _ = self.watch_once()
        _ = record.pop("idle_since")
        self.assertEqual(self.read_claim(), {**record, "work_idle_since": mac_test.timestamp(self.now)})
        send.assert_not_called()
        with mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacActive(1, 1)):
            _ = self.watch_once()
        self.assertEqual(self.read_claim(), record)

    def test_first_idle_pass_records_now_and_process_claim_uses_config_host(self) -> None:
        record = self.write_claim()
        _ = record.pop("remote_host")
        _ = self.paths.run.write_text(json.dumps(record))
        with mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()) as activity, \
             mock.patch.object(mac_test, "send_message") as send:
            _ = self.watch_once()
        self.assertEqual(activity.call_args.args[1], "config-mac")
        send.assert_not_called()
        self.assertEqual(self.read_claim(), {**record, "idle_since": mac_test.timestamp(self.now),
                          "work_idle_since": mac_test.timestamp(self.now)})

    def test_dead_process_claim_ends_pass_without_activity_write_or_message(self) -> None:
        record = self.write_claim()
        _ = record.pop("remote_host")
        _ = self.paths.run.write_text(json.dumps(record))
        before = self.paths.run.read_bytes()
        with mock.patch.object(process_identity, "process_start", return_value=process_identity.Started("different-process")), \
             mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()) as activity, \
             mock.patch.object(mac_test, "write_json") as write, \
             mock.patch.object(mac_test, "send_message") as send:
            self.assertFalse(mac_test.claim_watch_pass(self.paths, mac_test.read_config()))
            _ = self.watch_once()
        activity.assert_not_called()
        write.assert_not_called()
        send.assert_not_called()
        self.assertEqual(self.paths.run.read_bytes(), before)

    def test_process_claim_that_dies_during_activity_check_is_left_unchanged(self) -> None:
        record = self.write_claim(idle_since=mac_test.timestamp(self.now - timedelta(hours=1)))
        _ = record.pop("remote_host")
        _ = self.paths.run.write_text(json.dumps(record))
        before = self.paths.run.read_bytes()
        with mock.patch.object(process_identity, "process_start", side_effect=[process_identity.Started("owner-start"), process_identity.Started("different-process")]), \
             mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()) as activity, \
             mock.patch.object(mac_test, "write_json") as write, \
             mock.patch.object(mac_test, "send_message") as send:
            self.assertFalse(mac_test.claim_watch_pass(self.paths, mac_test.read_config()))
        activity.assert_called_once()
        write.assert_not_called()
        send.assert_not_called()
        self.assertEqual(self.paths.run.read_bytes(), before)

    def test_legacy_idle_claim_gains_work_idle_since_on_next_pass(self) -> None:
        record = self.write_claim(idle_since=mac_test.timestamp(self.now - timedelta(minutes=1)))
        with mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()):
            _ = self.watch_once()
        self.assertEqual(self.read_claim(), {**record, "work_idle_since": mac_test.timestamp(self.now)})

    def test_idle_pass_before_fifteen_minutes_keeps_claim(self) -> None:
        record = self.write_claim(idle_since=mac_test.timestamp(self.now - timedelta(minutes=15) + timedelta(seconds=1)),
                                  work_idle_since=mac_test.timestamp(self.now - timedelta(minutes=15) + timedelta(seconds=1)))
        with mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()), \
             mock.patch.object(mac_test, "send_message") as send:
            _ = self.watch_once()
        self.assertEqual(self.read_claim(), record)
        send.assert_not_called()

    def test_idle_release_sends_holder_one_message_and_starts_pending_block_watcher(self) -> None:
        record = self.write_claim(idle_since=mac_test.timestamp(self.now - timedelta(minutes=15)))
        _ = self.paths.block.write_text(json.dumps({
            "version": 2, "holder": "alice", "for": "rendering",
            "since": "2026-10-13T12:00:00+00:00", "expires": "2026-10-13T16:00:00+00:00",
            "session": "", "showrunner": "", "state": "pending", "ci": "not_configured",
            "waiting_on": {"kind": "local_run", "what": "alpha tests"},
        }))
        with mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()) as activity, \
             mock.patch.object(mac_test, "send_message", return_value=True) as send, \
             mock.patch.object(mac_test, "start_watcher") as block_watch:
            output = self.watch_once()
            _ = self.watch_once()
        self.assertFalse(self.paths.run.exists())
        activity.assert_called_once()
        block_watch.assert_called_once_with(self.paths)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], "session:holder-session")
        self.assertEqual(send.call_args.args[2], f"mac-claim-idle-{record['pid']}-{record['since']}")
        self.assertEqual(send.call_args.args[3], 0)
        text = (
            'Your Mac claim "alpha tests" (since 08:00) was released at 08:30: nothing ran on the Mac for 15 minutes, '
            + "so tests waiting for it can run. Claim it again before your next Mac command: "
            + "~/.claude/scripts/lib/py ~/.claude/scripts/mac_test/mac_test.py claim --pid $$ --what 'alpha tests' "
            + f"--worktree '{self.root}' --remote 'claim-mac' (see /build:mac)."
        )
        self.assertEqual(send.call_args.args[4], text)
        self.assertIn("released", output)
        arguments = mac_test.CliArguments()
        arguments.pid = cast(int, record["pid"])
        arguments.claim_id = cast(str, record["claim_id"])
        arguments.episode = cast(str, record["episode"])
        arguments.attempt = cast(str, record["attempt"])
        with mock.patch.object(mac_test, "start_watcher") as release_watch:
            self.assertEqual(mac_test.command_release(arguments, self.paths), 0)
        release_watch.assert_called_once_with(self.paths)

        with self.subTest(prepared_fence=True):
            from scripts.mac_test import offload, claim_state

            self.paths.block.unlink()
            record = self.write_claim(idle_since=mac_test.timestamp(self.now - timedelta(minutes=15)),
                                      work_idle_since=mac_test.timestamp(self.now - timedelta(minutes=15)))
            identity = claim_state.ClaimIdentity(cast(str, record["claim_id"]), cast(str, record["episode"]),
                                                 cast(str, record["attempt"]))

            def run_shell(command: str) -> subprocess.CompletedProcess[str]:
                return self.run_private_shell(command, self.root)

            prepared = run_shell(offload.prepare_start_fence_command(identity, "mac"))
            self.assertEqual(prepared.returncode, 0, prepared.stderr)
            fence_directory = self.root / offload.start_fence_relative(identity, "mac").parent
            pending = offload.pending_start_path(self.paths.target, identity)
            pending.parent.mkdir(parents=True, exist_ok=True)
            _ = pending.write_text("pending")
            pending_before = pending.read_bytes()
            transport_calls = 0

            def release_transport(arguments: list[str], **options: object) -> subprocess.CompletedProcess[str]:
                nonlocal transport_calls
                del options
                transport_calls += 1
                self.assertEqual((arguments[0], arguments[-2]), ("ssh", "claim-mac"))
                if transport_calls == 1:
                    return subprocess.CompletedProcess(arguments, 255, "", "private SSH failure")
                return run_shell(arguments[-1])

            with mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()), \
                 mock.patch.object(mac_test, "send_message", return_value=True) as send, \
                 mock.patch.object(subprocess, "run", side_effect=release_transport):
                _ = self.watch_once()
                self.assertEqual(self.read_claim(), record)
                self.assertEqual(pending.read_bytes(), pending_before)
                self.assertEqual(len(list(fence_directory.iterdir())), 1)
                send.assert_not_called()
                _ = self.watch_once()
            self.assertFalse(self.paths.run.exists())
            self.assertFalse(pending.exists())
            self.assertEqual(list(fence_directory.iterdir()), [])
            self.assertEqual(transport_calls, 2)
            send.assert_called_once()

    def test_idle_watcher_keeps_the_claim_and_fence_when_the_saved_host_lease_is_busy(self) -> None:
        from scripts.copies import copies
        from scripts.mac_test import offload

        saved = claim_state.CleanupOnlyMacRepository("repo-key", "alpha", "saved.json", "saved")
        record = self.write_claim(mac_repository=saved.record(), repo_name=saved.mirror_name, repo_key=saved.key,
                                  idle_since=mac_test.timestamp(self.now - timedelta(minutes=15)))
        self.paths.claims.mkdir()
        path = self.paths.run.rename(self.paths.claims / saved.claim_file)
        identity = claim_state.ClaimIdentity(cast(str, record["claim_id"]), cast(str, record["episode"]),
                                             cast(str, record["attempt"]))
        pending = offload.pending_start_path(self.paths.target, identity)
        pending.parent.mkdir(parents=True, exist_ok=True)
        _ = pending.write_text("pending")
        before = path.read_bytes()
        with mock.patch.object(remote_copy_records, "remote_registry", return_value=self.root / "mirror-registry"), \
             copies.remote_host_lease("claim-mac", exclusive=True), \
             mock.patch.object(process_identity, "process_start", return_value=process_identity.Gone()), \
             mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()) as activity, \
             mock.patch.object(offload, "read_leftovers") as check, mock.patch.object(mac_test, "send_message") as send:
            _ = self.watch_once()
        activity.assert_called_once_with(mac_test.read_config(), "claim-mac")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(pending.read_text(), "pending")
        check.assert_not_called()
        send.assert_not_called()

    def test_idle_watcher_reads_the_claim_again_under_the_lease(self) -> None:
        from scripts.mac_test import offload

        record = self.write_claim(idle_since=mac_test.timestamp(self.now - timedelta(minutes=15)))
        changed = {**record, "remote_host": "new-mac"}
        acquire = offload.mac_cleanup_lease

        @contextmanager
        def changed_host(saved: claim_state.SavedMacRepository,
                         host: str, target: str) -> Generator[None]:
            self.assertEqual(host, "claim-mac")
            with acquire(saved, host, target):
                _ = self.paths.run.write_text(json.dumps(changed))
                yield

        with mock.patch.object(remote_copy_records, "remote_registry", return_value=self.root / "mirror-registry"), \
             mock.patch.object(offload, "mac_cleanup_lease", side_effect=changed_host) as lease, \
             mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()), \
             mock.patch.object(mac_test, "command_release") as release:
            _ = self.watch_once()
        lease.assert_called_once()
        release.assert_not_called()
        self.assertEqual(self.read_claim(), changed)

    def test_idle_watcher_releases_a_later_claim_after_a_lease_open_error(self) -> None:
        expired = mac_test.timestamp(self.now - timedelta(minutes=20))
        records = self.write_repository_claims(idle_since=expired)
        oldest = self.paths.claims / "cargo-liner.json"
        _ = oldest.write_text(json.dumps({**records["cargo-liner"], "idle_since": expired,
                                         "since": mac_test.timestamp(self.now - timedelta(hours=1)),
                                         "remote_host": "blocked-mac"}))
        before = oldest.read_bytes()
        registry = self.root / "mirror-registry"
        lease = registry / (remote_copy_records.remote_key("blocked-mac", "") + ".host-lease")
        lease.mkdir(parents=True)
        with mock.patch.object(remote_copy_records, "remote_registry", return_value=registry), \
             mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()), \
             mock.patch.object(mac_test, "send_message") as send:
            output = self.watch_once()
        self.assertEqual(oldest.read_bytes(), before)
        self.assertFalse((self.paths.claims / "hana.json").exists())
        self.assertIn("Mac claim cleanup lease unavailable", output)
        self.assertIn(str(lease), output)
        self.assertLess(output.index(str(lease)), output.index('Your Mac claim "hana tests"'))
        send.assert_called_once()
        self.assertIn('Your Mac claim "hana tests"', cast(str, send.call_args.args[4]))

    def test_idle_watcher_skips_a_claim_with_an_invalid_mirror_root(self) -> None:

        _ = write_config_fixture(self.root / "mac_test.conf", "mirror_root=/invalid\n")
        expired = mac_test.timestamp(self.now - timedelta(minutes=20))
        records = self.write_repository_claims(idle_since=expired)
        oldest = self.paths.claims / "cargo-liner.json"
        saved = claim_state.CleanupOnlyMacRepository("repo-key", "cargo-liner", oldest.name, oldest.stem)
        _ = oldest.write_text(json.dumps({**records["cargo-liner"], "idle_since": expired,
                                         "since": mac_test.timestamp(self.now - timedelta(hours=1)),
                                         "repo_key": saved.key, "repo_name": saved.mirror_name,
                                         "mac_repository": saved.record()}))
        before = oldest.read_bytes()
        with mock.patch.object(conf, "_committed_files", return_value=()), \
             mock.patch.object(remote_copy_records, "remote_registry", return_value=self.root / "mirror-registry"), \
             mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()), \
             mock.patch.object(mac_test, "send_message") as send:
            output = self.watch_once()
        self.assertEqual(oldest.read_bytes(), before)
        self.assertFalse((self.paths.claims / "hana.json").exists())
        warning = "Mac claim cleanup lease unavailable"
        self.assertIn(warning, output)
        self.assertIn("mirror_root", output)
        self.assertLess(output.index(warning), output.index('Your Mac claim "hana tests"'))
        send.assert_called_once()
        self.assertIn('Your Mac claim "hana tests"', cast(str, send.call_args.args[4]))

    def test_release_reports_the_processes_that_hold_the_start_fence(self) -> None:
        from scripts.mac_test import offload
        from scripts.mac_test.offload_test_commands import write_shell

        expired = mac_test.timestamp(self.now - timedelta(minutes=15))
        record = self.write_claim(idle_since=expired, work_idle_since=expired)
        identity = claim_state.ClaimIdentity(cast(str, record["claim_id"]), cast(str, record["episode"]),
                                             cast(str, record["attempt"]))
        pending = offload.pending_start_path(self.paths.target, identity)
        pending.parent.mkdir(parents=True)
        pending.touch()
        lock = self.root / offload.start_fence_relative(identity, self.paths.target).with_suffix(".lock")
        lock.parent.mkdir(parents=True)
        write_shell(self.root / "lsof", r'''
[[ ${!#} == "$FENCE_FILE" ]] || exit 2
[[ ${FENCE_CHECK:-} != failed ]] || exit 2
printf 'p%s\0csettler\0\np2345\0ccargo helper\0\np3456\0crustc\0\n' "$PPID"
''')
        args = mac_test.CliArguments()
        args.pid = cast(int, record["pid"])
        args.claim_id, args.episode, args.attempt = identity.claim_id, identity.episode, identity.attempt

        def remote(arguments: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            del options
            self.assertEqual((arguments[0], arguments[-2]), ("ssh", "claim-mac"))
            return self.run_private_shell(arguments[-1], self.root)

        def slow_holder_check(arguments: list[str], *, timeout: float, **options: object) -> subprocess.CompletedProcess[str]:
            del options
            key = offload.pending_start_key(identity)
            output = f"dispatch_start_pending_mac={key}\n".encode()
            raise subprocess.TimeoutExpired(arguments, timeout, output=output)

        def no_answer(arguments: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            del options
            return subprocess.CompletedProcess(arguments, 255, "", "")

        with lock.open("w") as held, mock.patch.dict(os.environ, {
            "PATH": f"{self.root}:{os.environ['PATH']}", "FENCE_FILE": str(lock),
        }):
            fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            for case, reason, response in (
                ("found", "is held by 2345 cargo helper, 3456 rustc", remote),
                ("unreachable", "gave no answer", no_answer),
                ("failed", "is held; the holder check gave no answer", remote),
                ("slow", "gave no answer", slow_holder_check),
            ):
                with self.subTest(case=case), mock.patch.dict(os.environ, {"FENCE_CHECK": case}), \
                        mock.patch.object(subprocess, "run", side_effect=response):
                    stderr = io.StringIO()
                    with redirect_stderr(stderr):
                        self.assertEqual(mac_test.command_release(args, self.paths), 12)
                    self.assertEqual(stderr.getvalue(), f"cannot release: the remote start fence {reason}\n")
                    self.assertTrue(pending.exists())
                    self.assertEqual(self.read_claim(), record)
            for case, reason in (
                ("found", "is held by 2345 cargo helper, 3456 rustc"),
                ("failed", "is held; the holder check gave no answer"),
            ):
                with self.subTest(watcher=case), mock.patch.dict(os.environ, {"FENCE_CHECK": case}):
                    stderr = io.StringIO()
                    with mock.patch.object(remote_copy_records, "remote_registry", return_value=self.root / "mirror-registry"), \
                         mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()), \
                         mock.patch.object(mac_test, "send_message") as send, \
                         mock.patch.object(subprocess, "run", side_effect=remote), redirect_stderr(stderr):
                        _ = self.watch_once()
                    send.assert_not_called()
                    self.assertTrue(pending.exists())
                    self.assertEqual(self.read_claim(), record)
                    self.assertEqual(stderr.getvalue(), f"cannot release: the remote start fence {reason}\n")

    def test_stopped_copy_signals_only_the_start_fence_process_groups(self) -> None:
        cases: dict[str, StoppedCopyGroupCase] = {
            "the fence holders stay": {"expected": ["2344 SIGTERM", "2344 SIGKILL"]},
            "another group member stays": {
                "expected": ["2344 SIGTERM", "2344 SIGKILL"], "holders_end_on_term": True,
            },
            "a PID loses the fence": {
                "expected": ["2344 SIGTERM", "2344 SIGKILL"], "pid_loses_fence": True,
            },
            "new work reuses the group ID": {
                "expected": ["2344 SIGTERM"], "holders_end_on_term": True, "group_reused": True,
            },
            "a later member confirms the group": {
                "expected": ["2344 SIGTERM", "2344 SIGKILL"], "unreadable_pids": (2345,),
            },
            "an unreadable group does not stop another group": {
                "expected": ["2348 SIGTERM", "2348 SIGKILL"], "unreadable_pids": (2345, 2346), "separate_holder": True,
            },
            "an unreadable member outlives the fence holders": {
                "expected": [], "failure": FenceGroupFailure.HOLDERS_EXIT_DURING_SCAN,
            },
            "an unreadable holder closes the fence": {
                "expected": [], "failure": FenceGroupFailure.UNREADABLE_HOLDER_CLOSES_FENCE,
            },
            "a denied signal preserves the earlier identity error": {
                "expected": ["2344 SIGTERM"], "unreadable_pids": (2345,), "failure": FenceGroupFailure.SIGNAL_DENIED,
            },
            "the target is the caller's group at signal time": {
                "expected": [], "failure": FenceGroupFailure.CALLER_GROUP,
            },
        }
        for case, options in cases.items():
            with self.subTest(case), tempfile.TemporaryDirectory(dir=self.root) as directory:
                root = Path(directory)
                paths = mac_test.StatePaths(root / "state")
                paths.directory.mkdir()
                with mock.patch.object(self, "root", root), mock.patch.object(self, "paths", paths), \
                     mock.patch.dict(os.environ, {"HOME": directory, "MAC_TEST_STATE_DIR": str(paths.directory)}):
                    self.check_stopped_copy_groups(**options)

    def test_stopped_copy_refuses_a_different_mac_before_signalling(self) -> None:
        self.check_stopped_copy_groups(expected=[], replacement_mac=True)

    def check_stopped_copy_groups(self, *, expected: list[str], holders_end_on_term: bool = False,
                                  pid_loses_fence: bool = False, replacement_mac: bool = False,
                                  group_reused: bool = False, unreadable_pids: tuple[int, ...] = (),
                                  separate_holder: bool = False,
                                  failure: FenceGroupFailure = FenceGroupFailure.NONE) -> None:
        from scripts.mac_test import eligibility, offload
        from scripts.mac_test.offload_test_commands import write_shell

        saved = claim_state.CleanupOnlyMacRepository("repo-key", "alpha", "alpha.json", "alpha").for_remote_claim()
        record = self.write_claim(mac_repository=saved.record(), repo_name=saved.mirror_name, repo_key=saved.key)
        if replacement_mac:
            record["mac_watch_origin"] = {"mirror_root": self.original_root, "machine_id": self.machine_id}
            _ = self.paths.run.write_text(json.dumps(record))
            _ = write_shell(self.root / "ioreg", """printf '%s\n' '"IOPlatformUUID" = "11111111-2222-3333-4444-666666666666"'
""")
        self.paths.claims.mkdir()
        claim_path = self.paths.run.rename(self.paths.claims / saved.claim_file)
        identity = claim_state.ClaimIdentity(cast(str, record["claim_id"]), cast(str, record["episode"]),
                                             cast(str, record["attempt"]))
        scope_key = saved.fence_scope_key()
        pending = offload.pending_start_path(self.paths.target, identity, scope_key=scope_key)
        pending.parent.mkdir(parents=True)
        _ = pending.write_text(offload.MIRROR_OBSERVATION_ONLY)
        lock = self.root / offload.start_fence_relative(identity, self.paths.target, scope_key=scope_key).with_suffix(".lock")
        lock.parent.mkdir(parents=True)
        lock.touch()
        member = self.root / "group-member"
        if holders_end_on_term and not group_reused:
            member.touch()
        if separate_holder:
            (self.root / "second-group-holder").touch()
        if failure is FenceGroupFailure.UNREADABLE_HOLDER_CLOSES_FENCE:
            (self.root / "single-holder").touch()
        write_shell(self.root / "lsof", r'''
if [[ ${!#} == "$FENCE_FILE" ]]; then
    case " $* " in
        *" -a "*" -d 8 "*) ;;
        *) printf 'p3456\0cunrelated reader\0\n' ;;
    esac
    printf 'p%s\0cselector\0\np%s\0clsof\0\n' "$PPID" "$$"
    if [[ ! -e ended ]]; then
        if [[ ! -e gone ]]; then
            printf 'p2345\0cworker\0\n'
        fi
        if [[ ! -e single-holder ]]; then
            printf 'p2346\0cchild\0\n'
        fi
    fi
    if [[ -e second-group-holder ]]; then
        printf 'p2350\0csecond worker\0\n'
    fi
else
    [[ ${!#} == -Fpn ]] || exit 2
    printf 'p3456\nn/elsewhere\n'
fi
''')
        no_leftovers = replacement_mac or separate_holder or failure is not FenceGroupFailure.NONE
        write_shell(self.root / "pgrep", 'exit 1\n' if no_leftovers else 'printf "4567\\n"\n')
        python = f'''import ctypes, errno, os, pathlib, signal, struct, sys, time

def group_of(pid):
    if pid == 2350:
        return 2348
    assert pid in (2345, 2346, 2349), pid
    if {pid_loses_fence!r} and pid == 2345:
        pathlib.Path("gone").touch()
        return 2348
    return 2344

def signal_group(group, number):
    with open("groups", "a") as log:
        print(group, signal.Signals(number).name, file=log)
    if {failure is FenceGroupFailure.SIGNAL_DENIED!r}:
        raise PermissionError(errno.EPERM, "fixture refused the group signal")
    if group == 2348 and {separate_holder!r}:
        if number == signal.SIGKILL:
            pathlib.Path("second-group-holder").unlink()
        return
    if number == signal.SIGKILL or {holders_end_on_term!r}:
        pathlib.Path("ended").touch()
    if number == signal.SIGKILL and {group_reused!r}:
        pathlib.Path("replacement-signalled").touch()
    if number == signal.SIGKILL and {holders_end_on_term!r} and not {group_reused!r}:
        pathlib.Path("group-member").unlink()

class Libproc:
    def __init__(self):
        self.read_pids = set()

    def proc_listpids(self, selector, group, buffer, size):
        assert selector == 2, selector
        if group == 2348 and {separate_holder!r}:
            pids = [2350]
        else:
            assert group == 2344, group
            pids = [2346] if {pid_loses_fence!r} else [2345, 2346]
            if pathlib.Path("group-member").exists():
                pids.append(2349)
            if {failure is FenceGroupFailure.HOLDERS_EXIT_DURING_SCAN!r}:
                pids.append(2349)
        if buffer is None:
            return len(pids) * ctypes.sizeof(ctypes.c_int)
        buffer[:len(pids)] = pids
        if {failure is FenceGroupFailure.HOLDERS_EXIT_DURING_SCAN!r}:
            pathlib.Path("ended").touch()
        return len(pids) * ctypes.sizeof(ctypes.c_int)

    def proc_pidinfo(self, pid, flavor, argument, buffer, size):
        assert (flavor, argument, size) == (3, 1, 136), (flavor, argument, size)
        if {failure is FenceGroupFailure.HOLDERS_EXIT_DURING_SCAN!r} and pid == 2349:
            ctypes.set_errno(errno.EPERM)
            return 0
        if {failure is FenceGroupFailure.UNREADABLE_HOLDER_CLOSES_FENCE!r} and pid == 2345 and pid not in self.read_pids:
            self.read_pids.add(pid)
            pathlib.Path("gone").touch()
            ctypes.set_errno(errno.EPERM)
            return 0
        if pid in {unreadable_pids!r} and pid in self.read_pids:
            ctypes.set_errno(errno.EPERM)
            return 0
        self.read_pids.add(pid)
        if pid == 2350 and not pathlib.Path("second-group-holder").exists():
            ctypes.set_errno(errno.ESRCH)
            return 0
        ended = pathlib.Path("ended").exists()
        replacement = ended and pid == 2345 and {group_reused!r}
        if ended and not replacement and not (pid == 2349 and pathlib.Path("group-member").exists()):
            ctypes.set_errno(errno.ESRCH)
            return 0
        group = group_of(pid)
        info = bytearray(size)
        struct.pack_into("=I", info, 4, 2)
        struct.pack_into("=I", info, 100, group)
        struct.pack_into("=QQ", info, 120, 100, pid + replacement)
        ctypes.memmove(buffer, bytes(info), size)
        return size

def open_libproc(path, *, use_errno):
    assert path == "/usr/lib/libproc.dylib" and use_errno
    return Libproc()

ctypes.CDLL = open_libproc
os.getpgid = group_of
os.killpg = signal_group
groups_at_check = iter((2347, 2344) if {failure is FenceGroupFailure.CALLER_GROUP!r} else ())
os.getpgrp = lambda: next(groups_at_check, 2347)
time.sleep = lambda _seconds: None
program = sys.argv.pop(1)
exec(program)
'''
        write_shell(self.root / "python3", f'shift\nexec {shlex.quote(sys.executable)} -c {shlex.quote(python)} "$@"\n')

        results: list[subprocess.CompletedProcess[str]] = []

        def remote(arguments: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            del options
            command = 'kill() { printf "%s\\n" "$*" >> signals; }\n'
            result = self.run_private_shell(command + arguments[-1], self.root)
            results.append(result)
            return result

        with mock.patch.dict(os.environ, {"PATH": f"{self.root}:{os.environ['PATH']}", "FENCE_FILE": str(lock)}), \
             mock.patch.object(process_identity, "process_start", return_value=process_identity.Gone()), \
             mock.patch.object(remote_copy_records, "remote_registry", return_value=self.root / "mirror-registry"), \
             mock.patch.object(subprocess, "run", side_effect=remote):
            stopped = mac_test.EndStoppedWork(eligibility.KnownRepository("alpha"))
            answer = mac_test.release_exact_claims(self.paths, cast(int, record["pid"]), identity, "",
                                                   remote_work=stopped)
        groups = self.root / "groups"
        self.assertEqual(groups.read_text().splitlines() if groups.exists() else [], expected, results[0].stderr)
        self.assertFalse((self.root / "replacement-signalled").exists())
        self.assertFalse(member.exists())
        self.assertFalse((self.root / "signals").exists())
        if replacement_mac:
            self.assertEqual(answer, mac_test.ClaimReleaseRefused("the Mac identity changed"))
            self.assertTrue(lock.exists())
        elif separate_holder:
            self.assertEqual(results[0].returncode, 1)
            self.assertIn("start fence process group 2344", results[0].stderr)
            self.assertIsInstance(answer, mac_test.ClaimReleaseRefused)
            assert isinstance(answer, mac_test.ClaimReleaseRefused)
            self.assertIn("start fence process group 2344", answer.reason)
        elif failure is not FenceGroupFailure.NONE:
            result = results[0]
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertNotIn("dispatch_start_settled=", result.stdout)
            if failure is FenceGroupFailure.CALLER_GROUP:
                self.assertIn("start fence process group 2344, SIGTERM: refusing to signal the caller's own process group",
                              result.stderr.splitlines())
            else:
                self.assertIn("PID 2349" if failure is FenceGroupFailure.HOLDERS_EXIT_DURING_SCAN else "PID 2345",
                              result.stderr)
            if failure is FenceGroupFailure.SIGNAL_DENIED:
                self.assertIn("SIGTERM: [Errno 1] fixture refused the group signal", result.stderr)
            self.assertIsInstance(answer, mac_test.ClaimReleaseRefused)
        else:
            self.assertIn("leftovers=1\n", results[0].stdout)
            self.assertEqual(answer, mac_test.ClaimReleaseRefused("the remote work of the claim has not ended"))
        self.assertEqual(json.loads(claim_path.read_text()), record)
        self.assertTrue(lock.exists(), "the refused release removed the start fence")
        self.assertTrue(pending.exists())

    def test_stopped_holder_release_ends_remote_work_before_the_fence_settles(self) -> None:
        from scripts.copies import copies
        from scripts.mac_test import eligibility, offload, offload_folder_record, claim_state
        from scripts.mac_test.mirror_root import MacMirrorRoot

        _ = self.enterContext(mock.patch.object(remote_copy_records, "remote_registry", return_value=self.root / "mirror-registry"))
        # A copy stopped before its final status leaves remote work and a held start fence.
        for leftovers, held in ((0, False), (1, False), (0, True)):
            with self.subTest(leftovers=leftovers, held=held):
                record = self.write_claim()
                identity = claim_state.ClaimIdentity(cast(str, record["claim_id"]), cast(str, record["episode"]),
                                                     cast(str, record["attempt"]))
                prepared = self.run_private_shell(offload.prepare_start_fence_command(identity, "mac"), self.root)
                self.assertEqual(prepared.returncode, 0, prepared.stderr)
                fence_directory = self.root / offload.start_fence_relative(identity, "mac").parent
                pending = offload.pending_start_path(self.paths.target, identity)
                pending.parent.mkdir(parents=True, exist_ok=True)
                _ = pending.write_text("pending")
                scripts: list[str] = []
                stopped = mac_test.EndStoppedWork(eligibility.KnownRepository("alpha"))
                with copies.remote_host_lease("claim-mac", exclusive=True), \
                        mock.patch.object(offload, "read_leftovers") as check:
                    refused = mac_test.release_exact_claims(self.paths, cast(int, record["pid"]), identity, "",
                                                            remote_work=stopped)
                self.assertEqual(refused, mac_test.ClaimReleaseRefused("the cleanup lease is busy"))
                check.assert_not_called()
                self.assertEqual(self.read_claim(), record)
                self.assertTrue(pending.exists())

                def end_work(repository: offload_folder_record.MirrorScope, target: str, slot: int, *,
                             fence: Path, mode: offload.LeftoverCheckMode, mirror_root: MacMirrorRoot | None) -> str:
                    self.assertEqual((repository, target, slot), (offload_folder_record.ALL_MIRRORS, self.paths.target, 1))
                    self.assertEqual(self.root / fence, fence_directory / (pending.name + ".lock"))
                    self.assertIs(mode, offload.LeftoverCheckMode.STOP_FENCE_GROUPS)
                    self.assertIsNone(mirror_root)
                    return f"# ended-work\nprintf 'leftovers={leftovers}\\nrc=0\\n'"

                def remote(arguments: list[str], **options: object) -> subprocess.CompletedProcess[str]:
                    del options
                    self.assertEqual((arguments[0], arguments[-2]), ("ssh", "claim-mac"))
                    scripts.append(arguments[-1])
                    return self.run_private_shell(arguments[-1], self.root)

                fence = fence_directory / (pending.name + ".lock")
                with fence.open("r") as lock, \
                     mock.patch.object(offload, "leftover_check_script", side_effect=end_work), \
                     mock.patch.object(process_identity, "process_start", return_value=process_identity.Gone()), \
                     mock.patch.object(subprocess, "run", side_effect=remote), \
                     mock.patch.object(mac_test, "start_watcher"):
                    if held:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    answer = mac_test.release_exact_claims(self.paths, cast(int, record["pid"]), identity, "",
                                                          remote_work=stopped)
                self.assertEqual(len(scripts), 1)
                self.assertLess(scripts[0].index("ended-work"), scripts[0].index("dispatch_start_settled"))
                if not leftovers and not held:
                    self.assertEqual(answer, mac_test.ClaimsReleased(1, ()))
                    self.assertFalse(self.paths.run.exists())
                    self.assertFalse(pending.exists())
                    self.assertEqual(list(fence_directory.iterdir()), [])
                else:
                    if held:
                        self.assertIsInstance(answer, mac_test.ClaimReleaseRefused)
                        assert isinstance(answer, mac_test.ClaimReleaseRefused)
                        self.assertIn("the remote start fence is held", answer.reason)
                    else:
                        self.assertEqual(answer, mac_test.ClaimReleaseRefused("the remote work of the claim has not ended"))
                    self.assertEqual(self.read_claim(), record)
                    self.assertTrue(pending.exists())
                    self.assertTrue(fence.exists())
                    fence.unlink()
                    pending.unlink()
                    self.paths.run.unlink()

    def test_stopped_legacy_claim_counts_all_mirrors_without_a_pending_fence(self) -> None:
        from scripts.mac_test import eligibility, offload, offload_folder_record, claim_state

        record = self.write_claim()
        identity = claim_state.ClaimIdentity(cast(str, record["claim_id"]), cast(str, record["episode"]),
                                             cast(str, record["attempt"]))
        stopped = mac_test.EndStoppedWork(eligibility.KnownRepository("alpha"))
        observation = offload.LeftoverObservation(offload_folder_record.LeftoversRemain(1), "leftovers=1\nrc=0\n")
        with mock.patch.object(remote_copy_records, "remote_registry", return_value=self.root / "mirror-registry"), \
                mock.patch.object(process_identity, "process_start", return_value=process_identity.Gone()), \
                mock.patch.object(offload, "read_leftovers", return_value=observation), \
                mock.patch.object(offload, "leftover_check_script", return_value="count all mirrors") as check:
            result = mac_test.release_exact_claims(self.paths, cast(int, record["pid"]), identity, "", remote_work=stopped)
        check.assert_called_once_with(offload_folder_record.ALL_MIRRORS, self.paths.target, 1,
                                      fence=None, mode=offload.LeftoverCheckMode.STOP_FENCE_GROUPS, mirror_root=None)
        self.assertEqual(result, mac_test.ClaimReleaseRefused("the remote work of the claim has not ended"))
        self.assertEqual(self.read_claim(), record)

    def test_release_survives_a_watcher_pass_during_the_fence_settle(self) -> None:
        from scripts.buildlog import sync as buildlog_sync
        from scripts.mac_test import offload, claim_state

        # A watcher pass that lands during the settle adds bookkeeping; a new owner still refuses.
        transfer: buildlog_sync.TransferBytes = {"operation": "ssh_activity", "sent_bytes": 1992,
                                                 "received_bytes": 21, "complete": True}
        for new_owner in (False, True):
            with self.subTest(new_owner=new_owner):
                record = self.write_claim()
                identity = claim_state.ClaimIdentity(cast(str, record["claim_id"]), cast(str, record["episode"]),
                                                     cast(str, record["attempt"]))
                prepared = self.run_private_shell(offload.prepare_start_fence_command(identity, "mac"), self.root)
                self.assertEqual(prepared.returncode, 0, prepared.stderr)
                pending = offload.pending_start_path(self.paths.target, identity)
                pending.parent.mkdir(parents=True, exist_ok=True)
                _ = pending.write_text("pending")
                rewritten: dict[str, object] = {**record, "transfers": [transfer],
                                                "idle_since": "2026-10-13T12:01:00+00:00",
                                                "work_idle_since": "2026-10-13T12:01:00+00:00"}
                if new_owner:
                    rewritten["pid"] = cast(int, record["pid"]) + 1

                def remote(arguments: list[str], **options: object) -> subprocess.CompletedProcess[str]:
                    del options
                    _ = self.paths.run.write_text(json.dumps(rewritten))
                    return self.run_private_shell(arguments[-1], self.root)

                with mock.patch.object(subprocess, "run", side_effect=remote), \
                     mock.patch.object(mac_test, "start_watcher"):
                    answer = mac_test.release_exact_claims(self.paths, cast(int, record["pid"]), identity, "")
                if new_owner:
                    self.assertEqual(answer, mac_test.ClaimReleaseRefused("the exact claim changed during cleanup"))
                    self.assertEqual(self.read_claim(), rewritten)
                    self.assertTrue(pending.exists())
                    pending.unlink()
                    self.paths.run.unlink()
                else:
                    self.assertEqual(answer, mac_test.ClaimsReleased(1, (transfer,)))
                    self.assertFalse(self.paths.run.exists())
                    self.assertFalse(pending.exists())

    def test_process_claim_release_message_keeps_process_bound_claim_command(self) -> None:
        record = self.write_claim(idle_since=mac_test.timestamp(self.now - timedelta(minutes=15)))
        _ = record.pop("remote_host")
        _ = self.paths.run.write_text(json.dumps(record))
        with mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()), \
             mock.patch.object(mac_test, "send_message", return_value=True) as send:
            _ = self.watch_once()
        send.assert_called_once()
        self.assertEqual(send.call_args.args[4], (
            'Your Mac claim "alpha tests" (since 08:00) was released at 08:30: nothing ran on the Mac for 15 minutes, '
            + "so tests waiting for it can run. Claim it again before your next Mac command: "
            + f"~/.claude/scripts/lib/py ~/.claude/scripts/mac_test/mac_test.py claim --pid $$ --what 'alpha tests' --worktree '{self.root}' "
            + "(see /build:mac)."
        ))

    def test_remote_claim_release_command_quotes_host_and_job(self) -> None:
        _ = self.write_claim(what="alpha's tests", remote_host="host's name", worktree="/work/alpha's tree",
                             idle_since=mac_test.timestamp(self.now - timedelta(minutes=15)))
        with mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()), \
             mock.patch.object(mac_test, "send_message", return_value=True) as send:
            _ = self.watch_once()
        send.assert_called_once()
        self.assertEqual(send.call_args.args[4], (
            'Your Mac claim "alpha\'s tests" (since 08:00) was released at 08:30: nothing ran on the Mac for 15 minutes, '
            + "so tests waiting for it can run. Claim it again before your next Mac command: "
            + "~/.claude/scripts/lib/py ~/.claude/scripts/mac_test/mac_test.py claim --pid $$ "
            + "--what 'alpha'\"'\"'s tests' --worktree '/work/alpha'\"'\"'s tree' --remote 'host'\"'\"'s name' "
            + "(see /build:mac)."
        ))

    def write_repository_claims(self, **hana_changes: object) -> dict[str, dict[str, object]]:
        self.paths.claims.mkdir()
        records: dict[str, dict[str, object]] = {}
        for name in ("hana", "cargo-liner"):
            record: dict[str, object] = {
                "claim_id": f"claim-{name}", "episode": f"episode-{name}", "attempt": "attempt-1",
                "submitting_session": "holder-session",
                "pid": os.getpid(), "proc_start": "owner-start", "what": f"{name} tests",
                "worktree": f"/work/{name}", "since": "2026-10-13T12:00:00+00:00",
                "remote_host": "claim-mac", "holder_session": "holder-session",
            }
            if name == "hana":
                record.update(hana_changes)
            _ = (self.paths.claims / f"{name}.json").write_text(json.dumps(record))
            records[name] = record
        return records

    def read_repository_claim(self, name: str) -> dict[str, object]:
        return cast(dict[str, object], json.loads((self.paths.claims / f"{name}.json").read_text()))

    def test_one_activity_check_per_host_serves_every_repository_claim(self) -> None:
        records = self.write_repository_claims()
        with mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()) as activity, \
             mock.patch.object(mac_test, "send_message") as send:
            _ = self.watch_once()
        activity.assert_called_once()
        self.assertEqual(activity.call_args.args[1], "claim-mac")
        send.assert_not_called()
        for name, record in records.items():
            with self.subTest(name=name):
                self.assertEqual(self.read_repository_claim(name), {**record, "idle_since": mac_test.timestamp(self.now),
                          "work_idle_since": mac_test.timestamp(self.now)})

    def test_idle_release_removes_only_that_repository_claim(self) -> None:
        records = self.write_repository_claims(idle_since=mac_test.timestamp(self.now - timedelta(minutes=15)))
        with mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()) as activity, \
             mock.patch.object(mac_test, "send_message", return_value=True) as send:
            _ = self.watch_once()
        activity.assert_called_once()
        self.assertFalse((self.paths.claims / "hana.json").exists())
        self.assertEqual(self.read_repository_claim("cargo-liner"),
                         {**records["cargo-liner"], "idle_since": mac_test.timestamp(self.now),
                          "work_idle_since": mac_test.timestamp(self.now)})
        send.assert_called_once()
        self.assertTrue(cast(str, send.call_args.args[4]).endswith(
            "claim --pid $$ --what 'hana tests' --worktree '/work/hana' --remote 'claim-mac' (see /build:mac)."))

    def test_idle_release_keeps_a_remote_claim_until_its_configured_limit(self) -> None:
        _ = write_config_fixture(self.root / "mac_test.conf",
                                 "host=config-mac\nclaim_idle_minutes=7\nclaim_poll_seconds=60\n")
        idle_since = self.now - timedelta(minutes=7) + timedelta(seconds=1)
        idle_stamp = mac_test.timestamp(idle_since)
        records = self.write_repository_claims(repo_name="hana", repo_key="hana-key", cleanup_pending=True,
                                               idle_since=idle_stamp, work_idle_since=idle_stamp)
        path = self.paths.claims / "hana.json"
        with (mock.patch.object(process_identity, "process_start", return_value=process_identity.Gone()),
              mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()),
              mock.patch.object(mac_test, "send_message", return_value=True) as send):
            _ = self.watch_once()
            self.assertEqual(self.read_repository_claim("hana"), records["hana"])
            send.assert_not_called()

            self.now += timedelta(seconds=1)
            output = self.watch_once()
        self.assertFalse(path.exists())
        self.assertIn("nothing ran on the Mac for 7 minutes", output)
        send.assert_called_once()

    def test_idle_release_without_holder_session_prints_and_sends_nothing(self) -> None:
        record = self.write_claim(idle_since=mac_test.timestamp(self.now - timedelta(minutes=20)))
        _ = record.pop("holder_session")
        _ = self.paths.run.write_text(json.dumps(record))
        with mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()), \
             mock.patch.object(mac_test, "send_message") as send:
            output = self.watch_once()
        self.assertFalse(self.paths.run.exists())
        send.assert_not_called()
        self.assertIn("released", output)

    def test_idle_release_frees_a_kept_legacy_claim_with_a_relative_worktree(self) -> None:
        # A takeover refuses this claim (unknown cleanup scope); only the idle rule frees it (List 439).
        idle_stamp = mac_test.timestamp(self.now - timedelta(minutes=15) + timedelta(seconds=1))
        record = self.write_claim(worktree=".", pid=1073741824, proc_start="gone",
                                  idle_since=idle_stamp, work_idle_since=idle_stamp)
        with mock.patch.object(process_identity, "process_start", return_value=process_identity.Gone()), \
             mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()), \
             mock.patch.object(mac_test, "send_message", return_value=True):
            _ = self.watch_once()
            self.assertEqual(self.read_claim(), record)
            self.now += timedelta(seconds=1)
            output = self.watch_once()
        self.assertFalse(self.paths.run.exists())
        self.assertIn("nothing ran on the Mac for 15 minutes", output)

    def test_failed_activity_check_keeps_claim_and_idle_time(self) -> None:
        for idle_recorded in (False, True):
            with self.subTest(idle_recorded=idle_recorded):
                record = self.write_claim()
                if idle_recorded:
                    record["idle_since"] = mac_test.timestamp(self.now - timedelta(hours=1))
                    record["work_idle_since"] = mac_test.timestamp(self.now - timedelta(hours=1))
                    _ = self.paths.run.write_text(json.dumps(record))
                with mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.ActivityCheckFailed("ssh timed out")), \
                     mock.patch.object(mac_test, "send_message") as send:
                    _ = self.watch_once()
                self.assertEqual(self.read_claim(), record)
                send.assert_not_called()

    def test_pass_does_not_modify_claim_changed_during_activity_check(self) -> None:
        for field, value in (("pid", 1234), ("proc_start", "new-start"), ("since", "2026-10-13T12:01:00+00:00")):
            with self.subTest(field=field):
                original = self.write_claim(idle_since=mac_test.timestamp(self.now - timedelta(hours=1)))
                replacement = {**original, field: value}

                def check(config: mac_test.MacTestConfig, host: str) -> mac_test.MacIdle:
                    _ = config, host
                    _ = self.paths.run.write_text(json.dumps(replacement))
                    return mac_test.MacIdle()

                with mock.patch.object(mac_test, "check_mac_activity", side_effect=check), \
                     mock.patch.object(mac_test, "send_message") as send:
                    _ = self.watch_once()
                self.assertEqual(self.read_claim(), replacement)
                send.assert_not_called()

    def test_pass_does_not_restore_claim_removed_during_activity_check(self) -> None:
        _ = self.write_claim(idle_since=mac_test.timestamp(self.now - timedelta(hours=1)))

        def check(config: mac_test.MacTestConfig, host: str) -> mac_test.MacIdle:
            _ = config, host
            self.paths.run.unlink()
            return mac_test.MacIdle()

        with mock.patch.object(mac_test, "check_mac_activity", side_effect=check), \
             mock.patch.object(mac_test, "send_message") as send:
            _ = self.watch_once()
        self.assertFalse(self.paths.run.exists())
        send.assert_not_called()

    def test_watch_without_claim_or_with_another_watcher_checks_no_host(self) -> None:
        with mock.patch.object(mac_test, "check_mac_activity") as activity:
            _ = self.watch_once()
            _ = self.write_claim()
            with (self.paths.directory / "claim_watch.lock").open("a+") as claim_lock:
                fcntl.flock(claim_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                _ = self.watch_once()
                fcntl.flock(claim_lock.fileno(), fcntl.LOCK_UN)
        activity.assert_not_called()

    def test_start_claim_watcher_skips_unit_when_claim_watch_lock_is_held(self) -> None:
        with (self.paths.directory / "claim_watch.lock").open("a+") as claim_lock:
            fcntl.flock(claim_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.object(subprocess, "run") as run:
                mac_test.start_claim_watcher(self.paths)
            run.assert_not_called()
            fcntl.flock(claim_lock.fileno(), fcntl.LOCK_UN)

    def test_claim_watcher_forwards_configured_guest_state_root(self) -> None:
        state_root = self.root / "target state"
        with (mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(state_root)}),
              mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run):
            mac_test.start_claim_watcher(self.paths)
        run.assert_called_once()
        arguments = cast(list[str], run.call_args.args[0])
        self.assertIn(f"--setenv=BUILD_TARGETS_STATE_DIR={state_root}", arguments)
        self.assertEqual(arguments[-1], "watch-claim")

    def test_both_watchers_pass_the_absolute_mac_state_directory(self) -> None:
        cwd = self.root.resolve()
        relative = self.paths.directory.name
        for start in (mac_test.start_watcher, mac_test.start_claim_watcher):
            with (self.subTest(watcher=start.__name__), chdir(cwd),
                  mock.patch.dict(os.environ, {"MAC_TEST_STATE_DIR": relative}),
                  mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run):
                start(self.paths)
                run.assert_called_once()
                arguments = cast(list[str], run.call_args.args[0])
                delimiter = arguments.index("--")
                self.assertIn(f"--setenv=MAC_TEST_STATE_DIR={cwd / relative}", arguments[:delimiter])
                self.assertFalse(any(word.startswith("MAC_TEST_STATE_DIR=") for word in arguments[delimiter:]))

    def test_claim_watcher_passes_a_literal_guest_state_root_through_setenv(self) -> None:
        root = self.root / "target-${STATE_SUFFIX}"
        with (mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(root), "STATE_SUFFIX": "expanded"}),
              mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run):
            mac_test.start_claim_watcher(self.paths)
        run.assert_called_once()
        arguments = cast(list[str], run.call_args.args[0])
        delimiter = arguments.index("--")
        self.assertIn(f"--setenv=BUILD_TARGETS_STATE_DIR={root}", arguments[:delimiter])
        self.assertFalse(any(word.startswith("BUILD_TARGETS_STATE_DIR=") for word in arguments[delimiter:]))

    def test_watchers_leave_unset_state_root_overrides_unset(self) -> None:
        with mock.patch.dict(os.environ):
            _ = os.environ.pop("MAC_TEST_STATE_DIR", None)
            _ = os.environ.pop("BUILD_TARGETS_STATE_DIR", None)
            for start in (mac_test.start_watcher, mac_test.start_claim_watcher):
                with (self.subTest(watcher=start.__name__),
                      mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run):
                    start(self.paths)
                    run.assert_called_once()
                    arguments = cast(list[str], run.call_args.args[0])
                    roots = [word for word in arguments if word.removeprefix("--setenv=").startswith(
                        ("MAC_TEST_STATE_DIR=", "BUILD_TARGETS_STATE_DIR="))]
                    self.assertEqual(roots, [])

    def test_activity_check_requires_readable_success_and_uses_one_bounded_ssh(self) -> None:
        config = mac_test.read_config()
        for answer, expected in (("active=0\nwork=0\nrc=0\n", mac_test.MacIdle()), ("active=3\nwork=3\nrc=0\n", mac_test.MacActive(3, 3))):
            with self.subTest(answer=answer), mock.patch.object(
                subprocess, "run", return_value=subprocess.CompletedProcess([], 0, answer.encode(), b""),
            ) as run:
                self.assertEqual(mac_test.check_mac_activity(config, "claim-host"), expected)
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0][0], "ssh")
                self.assertEqual(run.call_args.args[0][-2], "claim-host")
                self.assertEqual(run.call_args.kwargs["timeout"], 10)
        for answer in ("active=0\n", "rc=0\n", "active=-1\nrc=0\n", "active=x\nrc=0\n", "active=0\nrc=1\n",
                       "active=3\nwork=x\nrc=0\n", "active=0\nwork=1\nrc=0\n", "active=3\nwork=-1\nrc=0\n"):
            with self.subTest(answer=answer), mock.patch.object(
                subprocess, "run", return_value=subprocess.CompletedProcess([], 0, answer.encode(), b""),
            ):
                self.assertIsInstance(mac_test.check_mac_activity(config, "claim-host"), mac_test.ActivityCheckFailed)
        for error in (OSError("ssh cannot start"), subprocess.TimeoutExpired("ssh", 10)):
            with self.subTest(error=error), mock.patch.object(subprocess, "run", side_effect=error):
                self.assertIsInstance(mac_test.check_mac_activity(config, "claim-host"), mac_test.ActivityCheckFailed)
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 255, b"active=0\nrc=0\n", b"unreachable")):
            self.assertIsInstance(mac_test.check_mac_activity(config, "claim-host"), mac_test.ActivityCheckFailed)

    def test_idle_alert_config_uses_shipped_values_and_rejects_invalid_overrides(self) -> None:
        path = self.root / "mac_test.conf"
        _ = mac_test.read_config()
        shipped = mac_test.idle_config(conf.read(path))
        committed = path.read_text()
        _ = write_config_fixture(path, "alert_seconds=7\nstale_seconds=13\n"
                                 + "repeat_minutes=17\nsend_timeout_s=19\n")
        _ = mac_test.read_config()
        configured = mac_test.idle_config(conf.read(path))
        self.assertEqual((configured.alert_seconds, configured.stale_seconds,
                          configured.repeat_minutes, configured.send_timeout_s), (7, 13, 17, 19))
        _ = write_config_fixture(path, "alert_seconds=nan\nstale_seconds=-1\n"
                                 + "repeat_minutes=bad\nsend_timeout_s=inf\n")
        with mock.patch.object(conf, "_committed_files", return_value=(committed,)), conf.diagnostics(report=False):
            _ = mac_test.read_config()
            self.assertEqual(mac_test.idle_config(conf.read(path)), shipped)
        with mock.patch.object(conf, "_committed_files", return_value=iter(())), \
             self.assertRaises(conf.Unusable):
            _ = mac_test.read_config()

    def test_default_and_named_macos_targets_require_idle_settings(self) -> None:
        path = self.root / "mac_test.conf"
        for target in ("", "mac"):
            with self.subTest(target=target):
                _ = write_config_fixture(path)
                self.assertEqual(mac_test.read_config(target).host, conf.read(path).text("host"))
                _ = path.write_text("\n".join(
                    line for line in path.read_text().splitlines() if not line.startswith("alert_seconds=")
                ) + "\n")
                with mock.patch.object(conf, "_committed_files", return_value=iter(())), \
                     conf.diagnostics(report=False), self.assertRaisesRegex(conf.Unusable, "alert_seconds"):
                    _ = mac_test.read_config(target)

    def test_claim_idle_settings_read_configured_values(self) -> None:
        path = self.root / "mac_test.conf"
        _ = write_config_fixture(path)
        config = mac_test.read_config()
        self.assertEqual((config.claim_idle_minutes, config.claim_poll_seconds), (15, 60))
        _ = write_config_fixture(path, "host=other-mac\nclaim_idle_minutes=0.5\nclaim_poll_seconds=2\n")
        config = mac_test.read_config()
        self.assertEqual((config.claim_idle_minutes, config.claim_poll_seconds), (0.5, 2))


@final
class DelayedMacLaunchTests(OffloadCommandFixture):
    def test_delayed_launch_refuses_a_different_boot(self) -> None:
        from scripts.mac_test import offload
        from scripts.mac_test.offload_test_commands import write_shell

        original_boot = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        new_boot = "aaaaaaaa-bbbb-cccc-dddd-ffffffffffff"
        self.fixture["probe_lines"].extend((
            "dispatch_mac_id=11111111-2222-3333-4444-555555555555",
            f"dispatch_mac_boot={original_boot}",
        ))
        self.sync_fixture()
        write_shell(self.bin_directory / "sysctl", 'printf "%s\\n" "$FIXTURE_LAUNCH_BOOT"\n')
        floor_command = offload.after_mac_floor_group
        payload = "fixture test started"

        def fake_test(mirror: str, command: str) -> str:
            if "lint nextest" in command:
                return shlex.join(["printf", "%s\\n", payload])
            return floor_command(mirror, command)

        def launch(controller: offload.ProcessController, arguments: Sequence[str],
                   limit: offload.CleanupAfterVerdict | offload.CleanupOnly | command_capture.NoCommandTimeLimit
                   = command_capture.NO_COMMAND_TIME_LIMIT) -> offload.RemoteRunStatus:
            self.assertIsInstance(limit, offload.CleanupAfterVerdict)
            self.assertIsInstance(controller.mac_attempt_boot, claim_state.MacAttemptBoot)
            for boot, status, expected in ((new_boot, 75, ""), (original_boot, 0, payload)):
                with self.subTest(boot=boot):
                    reply = subprocess.run(["/bin/sh", "-c", arguments[-1]], text=True, capture_output=True,
                        env={**os.environ, "FIXTURE_LAUNCH_BOOT": boot}, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                    self.assertEqual((reply.returncode, reply.stdout.strip()), (status, expected), reply.stderr)
            return offload.MacSshLocalError("the fixture checked the generated launch")

        with (mock.patch.object(offload, "after_mac_floor_group", side_effect=fake_test),
              mock.patch.object(offload.ProcessController, "stream_mac_run", autospec=True, side_effect=launch) as run):
            result = self.command()
        self.assertEqual(run.call_count, 1, result.stdout)


@final
class MachineOffOnPurposeTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = self.root / "mac-state"
        state.mkdir()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "CONF_DIR": str(self.root), "MAC_TEST_STATE_DIR": str(state),
            "BUILD_TARGETS_STATE_DIR": str(self.root / "targets"), "BUILD_HOLD_DIR": str(self.root / "holds")})))
        _ = write_config_fixture(self.root / "mac_test.conf")
        _ = write_config_fixture(self.root / "build_targets.conf", "enabled.mac=off\n")
        since = datetime.fromtimestamp(1000, timezone.utc)
        mac_test.write_block(state / "block.json", mac_test.ActiveMacBlock(
            "hana", "nate closes the Mac", since, since + timedelta(hours=1), mac_test.HolderQueue("hana"),
            mac_test.NO_SHOWRUNNER, "off_before", mac_test.FREE_MESSAGE_NOT_NEEDED))

    def test_the_switch_turns_off_only_its_machine(self) -> None:
        self.assertTrue(mac_test.machine_switched_off("mac"))
        _ = write_config_fixture(self.root / "mac_linux.conf")
        with self.subTest(target="mac-linux"), redirect_stderr(io.StringIO()) as warnings:
            self.assertFalse(mac_test.machine_switched_off("mac-linux"))
            self.assertEqual(warnings.getvalue(), "")
        for target in ("natedev", "hana-gpu"):
            with self.subTest(target=target):
                self.assertFalse(mac_test.machine_switched_off(target))
                _ = write_config_fixture(self.root / "build_targets.conf", f"enabled.{target}=off\n")
                self.assertTrue(mac_test.machine_switched_off(target))

    def test_a_block_or_a_hold_does_not_turn_a_machine_off(self) -> None:
        # A block and a hold stop work, not messages: the switch alone stops messages (List 2531).
        _ = write_config_fixture(self.root / "build_targets.conf", "enabled.mac=on\n")
        holds = self.root / "holds"
        holds.mkdir()
        _ = (holds / "research").write_text("2026-11-23T00:00:00Z image work\n")
        self.assertFalse(mac_test.machine_switched_off("mac"))
        self.assertFalse(mac_test.machine_switched_off("natedev"))

    def test_the_gpu_route_switch_turns_off_only_the_gpu_target(self) -> None:
        registry = self.root / "build_targets.conf"
        for value, expected in (("on", False), ("bad", False), ("off", True)):
            _ = write_config_fixture(registry, f"enabled.hana-gpu={value}\n")
            with self.subTest(value=value):
                self.assertIs(mac_test.machine_switched_off("hana-gpu"), expected)
                self.assertFalse(mac_test.machine_switched_off("natedev"))

    def off_on_purpose(self, *arguments: str) -> int:
        with mock.patch.object(sys, "argv", ["mac_test.py", "off-on-purpose", *arguments]):
            return mac_test.main()

    def test_off_on_purpose_exits_0_only_when_the_mac_switch_is_off(self) -> None:
        registry = self.root / "build_targets.conf"
        self.assertEqual(self.off_on_purpose(), 0)
        # A clear check stored before List 2531 passes --asking. The switch alone decides.
        self.assertEqual(self.off_on_purpose("--asking", "hana"), 0)
        _ = write_config_fixture(registry, "enabled.mac=on\n")
        self.assertEqual(self.off_on_purpose(), 1)
        self.assertEqual(self.off_on_purpose("--asking", "nate"), 1)


if __name__ == "__main__":
    _ = unittest.main()
