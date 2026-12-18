"""Private conversation-pause fixtures and real CLI calls without interpreter startup."""

from __future__ import annotations

from scripts.agents import remote

from collections.abc import Callable, Generator
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tempfile
from types import ModuleType
from typing import ClassVar, cast, override
import unittest
from unittest.mock import patch


from scripts.hooks import conversation_pause as conversation_pause
from scripts.direct.wait_for_test_state import wait_until
from scripts.production.cli_fixture import invoke_cli
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, isolated_staff_file
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS, LauncherHangGuard
from scripts.herdr.missing_binary import MISSING_HERDR_BIN
from scripts.message.process_test_support import direct_children

LIBRARY = Path(__file__).with_name("conversation_pause.py")
PROMPT_HOOK = Path(__file__).with_name("user-prompt-submit-conversation-pause.py")
STOP_HOOK = Path(__file__).with_name("stop-conversation-pause.py")
SETTINGS = LIBRARY.parent.parent.parent / "settings.json"
SESSION = "session-1"
NOW = 10_000
QUESTION = (
    "conversation-pause: the user has been quiet here for 15 minutes. Ask them this, "
    "word for word, and nothing else: Return to automatic updates? (yes / no) They "
    "return on their own in 5 minutes. Their yes or no is handled when they type it."
)
RESUME = (
    '"$HOME/.claude/scripts/lib/py" '
    '"$HOME/.claude/scripts/hooks/conversation_pause.py" resume'
)
RETURN_SCHEDULE = "They return 20 minutes after my last reply; I ask you first at 15."
ASK_AGAIN = "If you write again, I ask about them 15 minutes after my reply."
PAUSE_CONTEXT = (
    "Automatic updates for this session are paused while the user talks to you: "
    "status reports. Leave them off; the session asks the user before they return. "
    f"If the user asks for them back sooner, run: {RESUME}"
)
OTHER_ANSWER_CONTEXT = (
    'You asked the user "Return to automatic updates? (yes / no)" and they wrote '
    "something else. If their message answers that question, run "
    f"{RESUME} for yes or "
    '"$HOME/.claude/scripts/lib/py" '
    '"$HOME/.claude/scripts/hooks/conversation_pause.py" keep for no. Otherwise '
    "answer them and say nothing of the question; it comes back when they go quiet."
)
NO_CONTEXT = (
    'The user answered no to "Return to automatic updates?". They stay off until '
    f"the user asks for them; then run: {RESUME}. Confirm it in one line. That no "
    "answers only this question."
)


# The prompt that ended auto silence at 04:34 AST on 2026-10-22: Claude Code typed it in a showrunner.
IDLE_NOTICE = (
    '[Cross-session idle notice] "cargo-liner", which you asked to be notified about, is idle now '
    "— it finished a turn at 04:34."
)


def cross_session(sender: str, text: str) -> str:
    return (
        f'<cross-session-message from="uds:/tmp/source.sock" from-name="{sender}" '
        f'from-mode="default">\n{text}\n</cross-session-message>'
    )


def asked_not_read(asked_at: int) -> dict[str, object]:
    return {
        "kind": "asked",
        "asked_at": asked_at,
        "reading": {"kind": "not_read"},
    }


def asked_read(asked_at: int, replies_ended: int) -> dict[str, object]:
    return {
        "kind": "asked",
        "asked_at": asked_at,
        "reading": {"kind": "read", "replies_ended": replies_ended},
    }


def scheduled_wakeup(prompt: str, *, task_id: str = "scheduled-1", recurring: bool = True) -> dict[str, object]:
    return {
        "id": task_id,
        "schedule": "0 * * * *",
        "recurring": recurring,
        "prompt": prompt,
    }


def retain_children[**Arguments](
    start: Callable[Arguments, subprocess.Popen[str] | subprocess.Popen[bytes]],
    children: list[subprocess.Popen[str] | subprocess.Popen[bytes]],
) -> Callable[Arguments, subprocess.Popen[str] | subprocess.Popen[bytes]]:
    """Keep detached handles alive until the hook has returned and can be reaped."""
    def launch(*args: Arguments.args, **kwargs: Arguments.kwargs) -> subprocess.Popen[str] | subprocess.Popen[bytes]:
        child = start(*args, **kwargs)
        children.append(child)
        return child

    return launch


def retain_spawns[**Arguments](spawn: Callable[Arguments, int], pids: list[int]) -> Callable[Arguments, int]:
    """Keep each detached pid so the fixture reaps it before the hook call returns."""
    def launch(*args: Arguments.args, **kwargs: Arguments.kwargs) -> int:
        pid = spawn(*args, **kwargs)
        pids.append(pid)
        return pid

    return launch


REAL_POSIX_SPAWNP = os.posix_spawnp


@contextmanager
def reaped_spawns() -> Generator[None]:
    """Reap every detached child that the block starts; an outer block reaps for a nested one."""
    if os.posix_spawnp is not REAL_POSIX_SPAWNP:
        yield
        return
    spawned: list[int] = []
    try:
        with patch.object(os, "posix_spawnp", retain_spawns(REAL_POSIX_SPAWNP, spawned)):
            yield
    finally:
        for pid in spawned:
            reap(pid)


def reap(pid: int) -> None:
    """Wait for a detached child, and end it when it outlives the hang guard."""
    if sys.platform == "linux":
        descriptor = os.pidfd_open(pid)
        try:
            ready, _, _ = select.select([descriptor], [], [], TEST_HANG_GUARD_SECS)
            if not ready:
                os.kill(pid, signal.SIGKILL)
        finally:
            os.close(descriptor)
    _ = os.waitpid(pid, 0)


class ConversationPauseFixture(unittest.TestCase):
    run_in_subprocess: ClassVar[bool] = False
    fixture_snapshot: ClassVar[Path]
    root: Path = Path()
    notifier_root: Path = Path()
    pause_root: Path = Path()
    showrunner_root: Path = Path()
    escalate_root: Path = Path()
    notifier_log: Path = Path()
    sessions_log: Path = Path()
    send_log: Path = Path()
    notifier_stub: Path = Path()
    sessions_stub: Path = Path()
    send_stub: Path = Path()
    activity_log: Path = Path()
    activity_stub: Path = Path()
    socket_path: Path = Path()
    environment: dict[str, str] = {}

    @classmethod
    @override
    def setUpClass(cls) -> None:
        directory = tempfile.TemporaryDirectory(prefix="conversation-pause-test-")
        cls.addClassCleanup(directory.cleanup)
        built = Path(directory.name) / "case"
        cls.fixture_snapshot = Path(directory.name) / "snapshot"
        builder = cls()
        builder.root = built
        builder.build_fixture()
        _ = shutil.copytree(built, cls.fixture_snapshot)
        shutil.rmtree(built)

    @override
    def setUp(self) -> None:
        # Each test gets its own root: a detached hook child that outlives its test writes
        # only into that test's root, never into the root of the next test.
        self.root = Path(tempfile.mkdtemp(prefix="case-", dir=self.fixture_snapshot.parent))
        self.addCleanup(shutil.rmtree, self.root)
        self.addCleanup(self.assert_no_child_left, direct_children())
        _ = shutil.copytree(self.fixture_snapshot, self.root, dirs_exist_ok=True)
        self.bind_environment()
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", self.environment))
        _ = self.showrunner_timer("demo")

    def assert_no_child_left(self, before: set[int]) -> None:
        """Before the root goes, prove that no child of this test still runs or waits to be reaped."""
        self.assertEqual(direct_children() - before, set())

    def build_fixture(self) -> None:
        self.root.mkdir()
        self.notifier_root = self.root / "notifier"
        self.notifier_root.mkdir()
        self.pause_root = self.root / "conversation-pause"
        self.showrunner_root = self.root / "showrunner"
        self.escalate_root = self.root / "escalate"
        self.notifier_log = self.root / "notifier.args"
        self.sessions_log = self.root / "sessions.args"
        self.send_log = self.root / "send.args"
        self.socket_path = self.root / "session.sock"
        self.notifier_stub = self.root / "notifier.py"
        _ = self.notifier_stub.write_text(
            """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import shutil
import sys
import threading

TEST_HANG_GUARD_SECS = __TEST_HANG_GUARD_SECS__

args = sys.argv[1:]
with Path(os.environ["NOTIFIER_LOG"]).open("a") as log:
    log.write(json.dumps(args) + "\\n")
action, name = args[:2]
root = Path(os.environ["NOTIFIER_STATE_DIR"])
instance = root / name
if action == "new" and os.environ.get("FAIL_NEW") == "1":
    print("notifier new refused", file=sys.stderr)
    sys.exit(9)
if action in {"stop", "pause"}:
    if os.environ.get("STOP_HOLD") == "1":
        threading.Event().wait(TEST_HANG_GUARD_SECS)
    if name in os.environ.get("FAIL_STOP_FOR", "").split(","):
        print(f"notifier stop refused for {name}", file=sys.stderr)
        sys.exit(8)
if action in {"resume", "unpause"} and name in os.environ.get("FAIL_RESUME_FOR", "").split(","):
    print(f"notifier resume refused for {name}", file=sys.stderr)
    sys.exit(8)
if action in {"stop", "resume", "pause", "unpause"} and instance.exists():
    # Mirrors notifier.sh: `pause` marks a running timer, `unpause` brings back only a marked one,
    # and `stop` or `resume` clears the mark.
    state = instance / "state"
    lines = state.read_text().splitlines()
    enabled = "ENABLED=1" in lines
    paused = "PAUSED=1" in lines
    if action == "pause":
        paused, enabled = enabled, False
    elif action == "unpause":
        if paused:
            print("next_due=1")
        enabled = enabled or paused
        paused = False
    else:
        paused, enabled = False, action == "resume"
    kept = [line for line in lines if not line.startswith(("ENABLED=", "PAUSED="))]
    marks = [f"ENABLED={int(enabled)}"] + (["PAUSED=1"] if paused else [])
    state.write_text("\\n".join(marks + kept) + "\\n")
elif action == "new":
    instance.mkdir(parents=True, exist_ok=True)
    command = args[args.index("--run") + 1]
    (instance / "conf").write_text(f"EVERY=1\\nRUN={command}\\n")
    (instance / "state").write_text("ENABLED=1\\nNEXT_DUE=1\\n")
elif action == "remove":
    shutil.rmtree(instance, ignore_errors=True)
""".replace("__TEST_HANG_GUARD_SECS__", str(TEST_HANG_GUARD_SECS))
        )
        self.notifier_stub.chmod(0o755)
        self.sessions_stub = self.root / "sessions.py"
        _ = self.sessions_stub.write_text(
            """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

with Path(os.environ["SESSIONS_LOG"]).open("a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if os.environ.get("SESSION_RUNNING", "1") != "0":
    print(os.environ["SESSION_SOCKET"])
else:
    sys.exit(1)
"""
        )
        self.sessions_stub.chmod(0o755)
        self.send_stub = self.root / "send.py"
        _ = self.send_stub.write_text(
            """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

with Path(os.environ["SEND_LOG"]).open("a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if os.environ.get("FAIL_SEND") == "1":
    print("delivery failed", file=sys.stderr)
    sys.exit(7)
if os.environ.get("SEND_RESULT") == "PENDING":
    print("PENDING: one copy waits")
    sys.exit(5)
if os.environ.get("SEND_RESULT") == "QUEUED":
    print("QUEUED: delivery pending")
    sys.exit(1)
print("SENT: delivered")
"""
        )
        self.send_stub.chmod(0o755)
        self.activity_log = self.root / "auto-silence.args"
        self.activity_stub = self.root / "auto_silence.py"
        _ = self.activity_stub.write_text(
            """#!/usr/bin/env python3
import json
import os
import sys

with open(os.environ["AUTO_SILENCE_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
"""
        )
        self.activity_stub.chmod(0o755)
    def bind_environment(self) -> None:
        self.notifier_root = self.root / "notifier"
        self.pause_root = self.root / "conversation-pause"
        self.showrunner_root = self.root / "showrunner"
        self.escalate_root = self.root / "escalate"
        self.notifier_log = self.root / "notifier.args"
        self.sessions_log = self.root / "sessions.args"
        self.send_log = self.root / "send.args"
        self.socket_path = self.root / "session.sock"
        self.notifier_stub = self.root / "notifier.py"
        self.sessions_stub = self.root / "sessions.py"
        self.send_stub = self.root / "send.py"
        self.activity_log = self.root / "auto-silence.args"
        self.activity_stub = self.root / "auto_silence.py"
        self.environment = {
            **os.environ,
            "HOME": str(self.root),
            "HERDR_BIN": MISSING_HERDR_BIN,
            "CLAUDE_CODE_SESSION_ID": SESSION,
            "NOTIFIER_STATE_DIR": str(self.notifier_root),
            "SHOWRUNNER_STATE_DIR": str(self.showrunner_root),
            "ESCALATE_STATE_DIR": str(self.escalate_root),
            "CONVERSATION_PAUSE_STATE_DIR": str(self.pause_root),
            "CONVERSATION_PAUSE_NOTIFIER": str(self.notifier_stub),
            "CONVERSATION_PAUSE_SESSIONS": str(self.sessions_stub),
            "CONVERSATION_PAUSE_SEND": str(self.send_stub),
            "CONVERSATION_PAUSE_NOW_EPOCH": str(NOW),
            "CONVERSATION_PAUSE_HOOK_BUDGET": str(TEST_HANG_GUARD_SECS),
            "NOTIFIER_LOG": str(self.notifier_log),
            "SESSIONS_LOG": str(self.sessions_log),
            "SEND_LOG": str(self.send_log),
            "SESSION_SOCKET": str(self.socket_path),
            "SESSION_RUNNING": "1",
            # The detached auto silence call outlives the hook. Only a test that reads the log
            # writes one (`record_activity`); in-process scripts reap it before they return.
            "AUTO_SILENCE_COMMAND": shutil.which("true") or "/bin/true",
            "AUTO_SILENCE_LOG": str(self.activity_log),
        }

    def showrunner_timer(self, name: str) -> str:
        """Return the timer name for a production fixture."""
        doc = self.root / f"{name}-production.md"
        if not doc.exists():
            _ = doc.write_text(f"# {name}\n")
        owner = fixture_member("showrunner", name=name, doc=staff.LiveDoc(remote.local_machine(), doc))
        return f"showrunner-{owner.id}"

    def create_instance(
        self,
        name: str,
        *,
        session_id: str = SESSION,
        enabled: bool = True,
        paused: bool = False,
        sender: str = "",
        run: str = "",
    ) -> Path:
        instance = self.notifier_root / name
        instance.mkdir()
        if run:
            conf = f"EVERY=1\nRUN={run}\n"
        else:
            conf = f"TARGET=session:{session_id}\nEVERY=5\nCOMMAND=report\n"
            if sender:
                conf += f"FROM={sender}\n"
        _ = (instance / "conf").write_text(conf)
        self.set_enabled(instance, enabled, paused=paused)
        return instance

    def set_enabled(self, instance: Path, enabled: bool, *, paused: bool = False) -> None:
        """`paused` marks the timer as one a conversation pause stopped, as `notifier.sh pause` does."""
        mark = "PAUSED=1\n" if paused else ""
        _ = (instance / "state").write_text(
            f"ENABLED={int(enabled)}\n{mark}NEXT_DUE=12000\n"
        )

    def write_record(
        self,
        phase: dict[str, object],
        *,
        instances: tuple[str, ...] = (),
        session_id: str = SESSION,
        scheduled: bool = True,
    ) -> Path:
        # A paused item is one whose schedule still exists; `scheduled=False` writes a record
        # naming schedules removed since, as switching a production to on demand does. An item
        # the test has not set up yet is set up as the pause leaves it: stopped and marked.
        for name in instances if scheduled else ():
            (self.notifier_root / name).mkdir(exist_ok=True)
        for name in instances if scheduled else ():
            if not (self.notifier_root / name / "state").exists():
                self.set_enabled(self.notifier_root / name, False, paused=True)
        self.pause_root.mkdir(parents=True, exist_ok=True)
        path = self.pause_root / f"{session_id}.json"
        _ = path.write_text(json.dumps({
            "session_id": session_id,
            "instances": list(instances),
            "phase": phase,
        }))
        return path

    def record(self, session_id: str = SESSION) -> dict[str, object]:
        return cast(
            dict[str, object],
            json.loads((self.pause_root / f"{session_id}.json").read_text()),
        )

    def scheduled_prompts_path(self, session_id: str = SESSION) -> Path:
        return self.pause_root / "scheduled-prompts" / f"{session_id}.json"

    def scheduled_prompts(self, session_id: str = SESSION) -> list[str]:
        entries = cast(list[dict[str, object]], json.loads(self.scheduled_prompts_path(session_id).read_text()))
        return [cast(str, entry["prompt"]) for entry in entries]

    def calls(self, path: Path) -> list[list[str]]:
        if not path.exists():
            return []
        return [cast(list[str], json.loads(line)) for line in path.read_text().splitlines()]

    def wait_for_path(self, path: Path) -> None:
        wait_until(path.exists, path.parent, TEST_HANG_GUARD_SECS)
        self.assertTrue(path.exists(), f"timed out waiting for {path}")

    def run_prompt(
        self,
        prompt: str,
        *,
        now: int = NOW,
        extra: dict[str, object] | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        payload: dict[str, object] = {"session_id": SESSION, "prompt": prompt}
        if extra is not None:
            payload.update(extra)
        environment = {
            **self.environment,
            "CONVERSATION_PAUSE_NOW_EPOCH": str(now),
        }
        if extra_env is not None:
            environment.update(extra_env)
        return self.invoke(
            [sys.executable, str(PROMPT_HOOK)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=False,
            env=environment,
        )

    def run_stop(
        self,
        *,
        now: int = NOW,
        extra: dict[str, object] | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        payload: dict[str, object] = {"session_id": SESSION}
        if extra is not None:
            payload.update(extra)
        environment = {
            **self.environment,
            "CONVERSATION_PAUSE_NOW_EPOCH": str(now),
        }
        if extra_env is not None:
            environment.update(extra_env)
        return self.invoke(
            [sys.executable, str(STOP_HOOK)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=False,
            env=environment,
        )

    def run_cli(
        self,
        *args: str,
        now: int = NOW,
        session_id: str = SESSION,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        environment = {
            **self.environment,
            "CLAUDE_CODE_SESSION_ID": session_id,
            "CONVERSATION_PAUSE_NOW_EPOCH": str(now),
        }
        if extra_env is not None:
            environment.update(extra_env)
        return self.invoke(
            [sys.executable, str(LIBRARY), *args],
            capture_output=True,
            text=True,
            check=False,
            env=environment,
        )

    def run_tick_with_prompt_during_send(
        self,
        prompt: str,
        *,
        now: int,
    ) -> subprocess.CompletedProcess[str]:
        send = self.root / "send-through-prompt-hook.py"
        _ = send.write_text(
            """#!/usr/bin/env python3
import json
import os
import subprocess
import sys

result = subprocess.run(
    [sys.executable, os.environ["PROMPT_HOOK"]],
    input=json.dumps({
        "session_id": os.environ["CLAUDE_CODE_SESSION_ID"],
        "prompt": os.environ["DELIVERED_PROMPT"],
    }),
    capture_output=True,
    text=True,
    check=False,
)
if result.returncode != 0 or result.stdout or result.stderr:
    print("prompt hook delivery failed", file=sys.stderr)
    sys.exit(8)
print("SENT: delivered")
"""
        )
        send.chmod(0o755)
        return self.run_cli(
            "tick",
            now=now,
            extra_env={
                "CONVERSATION_PAUSE_SEND": str(send),
                "DELIVERED_PROMPT": prompt,
                "PROMPT_HOOK": str(PROMPT_HOOK),
            },
        )

    def parsed_reply(self, result: subprocess.CompletedProcess[str]) -> dict[str, object]:
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return cast(dict[str, object], json.loads(result.stdout))

    def record_activity(self) -> None:
        """Make the detached auto silence call write its arguments; every write then needs a wait."""
        self.environment["AUTO_SILENCE_COMMAND"] = str(self.activity_stub)

    def activity_calls(self, expected: int) -> list[list[str]]:
        """The detached call lands after the hook exits: wait for `expected` lines by file event."""
        def recorded() -> bool:
            return self.activity_log.exists() and len(self.activity_log.read_text().splitlines()) >= expected

        try:
            wait_until(recorded, self.root, TEST_HANG_GUARD_SECS)
        except TimeoutError:
            return []
        return [cast(list[str], json.loads(line)) for line in self.activity_log.read_text().splitlines()]

    def invoke(self, command: list[str], *, input: str = "", capture_output: bool = True,
               text: bool = True, check: bool = False,
               env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        # Process tests use the executable and its deadline.
        if self.run_in_subprocess:
            return subprocess.run(command, input=input, capture_output=capture_output,
                                  text=text, check=check, env=env, timeout=TEST_HANG_GUARD_SECS)

        # Run the work in this process so it uses the fixture's streams and patches.
        env = {**env, "CONVERSATION_PAUSE_HOOK_BUDGET": "0"}
        real_run = subprocess.run

        def run_child(command: list[str], *, capture_output: bool = False,
                      text: bool = False, check: bool = False,
                      timeout: float | None = None) -> subprocess.CompletedProcess[str]:
            script = Path(command[0])
            if script.is_relative_to(self.root) and script.suffix == ".py":
                result = self.execute_script(script, command[1:], dict(os.environ))
                if check:
                    result.check_returncode()
                return result
            return real_run(command, capture_output=capture_output, text=text,
                            check=check, timeout=timeout)

        children: list[subprocess.Popen[str] | subprocess.Popen[bytes]] = []
        try:
            with LauncherHangGuard("conversation-pause fixture").protect(), patch.object(
                subprocess, "run", run_child,
            ), patch.object(
                subprocess, "Popen", retain_children(subprocess.Popen, children),
            ):
                return self.execute_script(Path(command[1]), command[2:], env, input)
        finally:
            for child in children:
                _ = child.wait(timeout=TEST_HANG_GUARD_SECS)

    def execute_script(self, script: Path, arguments: list[str], environment: dict[str, str],
                       stdin: str = "") -> subprocess.CompletedProcess[str]:
        module = ModuleType("__main__")
        module.__file__ = str(script)
        code = compile(script.read_text(), str(script), "exec")

        def main() -> int:
            exec(code, vars(module))
            return 0

        # Set the alert module's state path to the temporary home.
        with patch.dict(os.environ, environment, clear=True):
            from scripts.message import escalate

        with patch.object(sys, "stdin", io.StringIO(stdin)), patch.object(
            escalate, "STATE", Path(environment["ESCALATE_STATE_DIR"]),
        ), patch.dict(sys.modules, {"__main__": module}), reaped_spawns():
            return invoke_cli(module, main, arguments, environment, self.root)
