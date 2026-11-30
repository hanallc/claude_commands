"""add_showrunner.py through its CLI, with fake herdr, the session records and the
message sender: nothing real starts and nothing real is sent."""
from __future__ import annotations

from scripts.lib.checkout_test_support import write_python_tool

from scripts.agents import remote

import functools
import json
import os
import shutil
import signal
import time
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import CodeType, ModuleType, SimpleNamespace
from typing import ClassVar, cast, override
from unittest.mock import patch

from scripts.production.cli_fixture import invoke_cli
from scripts.production.add_unit_test_support import fixture_claude_name_lookup, fixture_claude_pane_launch
from scripts.accounts import accounts
from scripts.whoami.account_test_support import create_claude_account, write_claude_account
from scripts.production import add_showrunner, production_doc
from scripts.production import showrunners, showrunner_tree, staff
from scripts.production.production_names import GUARD_READY_FILE, LIVE_DOCUMENT_SUFFIX, MERGE_CHECKOUT_FIELD
from scripts.herdr import herdr, pane_launch
from scripts.hooks.codex_hooks import SHOWRUNNER_GUARD, SHOWRUNNER_GUARD_POST
from scripts.message import sessions
from scripts.herdr.fake_herdr import CommandResponse
from scripts.production.fake_unit_host import private_process_registry, confirm_tab_close, native_claude, process as write_process

SCRIPT = Path(__file__).with_name("add_showrunner.py")
SHARED = herdr.SHARED_SESSION
PARENT_SESSION = "1c1dbca4-3e25-5434-9285-b225246489a5"
STUB = '''#!__PYTHON__
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

state = Path(os.environ["STUB_STATE"])
name = Path(sys.argv[0]).name
args = sys.argv[1:]
with (state / "events.jsonl").open("a") as events:
    events.write(json.dumps({"command": name, "args": args,
                             "claude_env": sorted(key for key in os.environ if key.startswith("CLAUDE_"))}) + "\\n")
if name == "systemd-run":
    raise SystemExit(subprocess.run(args[3:], check=False).returncode)
'''
SESSIONS = '''import json, os, pathlib, sys
command, target = sys.argv[1:]
for path in pathlib.Path(os.environ["NOTIFIER_SESSIONS_DIR"]).glob("*.json"):
    record = json.loads(path.read_text())
    if command == "socket" and target == "session:" + record["sessionId"]:
        print(record["messagingSocketPath"])
        raise SystemExit(0)
raise SystemExit(1)
'''
SEND = '''import json, os, sys
with open(os.environ["TEST_SENT"], "a") as handle:
    handle.write(json.dumps(sys.argv[1:]) + "\\n")
'''


from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id
from scripts.lib.fork_test_support import ForkChild, ForkChildren
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


@functools.cache
def tool_code(path: str, source: str) -> CodeType:
    """Compile a fixture tool once for each source; one test runs the same tool many times."""
    return compile(source, path, "exec")


def write_guard_proof(root: Path, state: Path, repository: Path) -> None:
    settings = root / "guard-settings.json"
    codex_home = root / "guard-codex"
    codex_home.mkdir(exist_ok=True)
    events = ("PreToolUse", "PostToolUse")
    claude = [{"settings": str(settings), "event": event, "matcher": "Bash", "command": f"claude-{event}"}
              for event in events]
    codex = [{"event": hook.event, "matcher": hook.matcher, "command": hook.command}
             for hook in (SHOWRUNNER_GUARD, SHOWRUNNER_GUARD_POST)]

    def registrations(entries: list[dict[str, str]]) -> str:
        return json.dumps({"hooks": {event: [
            {"matcher": entry["matcher"], "hooks": [{"type": "command", "command": entry["command"]}]}
            for entry in entries if entry["event"] == event] for event in events}})

    revision = subprocess.run(["git", "-C", str(repository), "rev-parse", "refs/heads/main"],
                              check=True, capture_output=True, text=True).stdout.strip()
    _ = settings.write_text(registrations(claude), encoding="utf-8")
    _ = (codex_home / "hooks.json").write_text(registrations(codex), encoding="utf-8")
    state.mkdir(parents=True, exist_ok=True)
    _ = (state / GUARD_READY_FILE).write_text(json.dumps({
        "version": 1, "revision": revision, "recorded_at": "2026-11-20T00:00:00Z",
        "claude": claude,
        "codex": [{**entry, "codex_home": str(codex_home), "tool": tool}
                  for entry in codex for tool in ("Bash", "apply_patch")],
    }), encoding="utf-8")


def run_forked_tool(tool: Callable[[], subprocess.CompletedProcess[str]]) -> int:
    """Run a fixture tool in a fork child as an exec child runs: no descriptor beyond its output."""
    keep = {0, 1, 2, sys.stdout.fileno(), sys.stderr.fileno()}
    for name in os.listdir("/dev/fd"):
        if int(name) not in keep:
            try:
                os.close(int(name))
            except OSError:
                pass
    result = tool()
    _ = sys.stdout.write(result.stdout)
    _ = sys.stderr.write(result.stderr)
    return result.returncode


class ForkedTool:
    """A forked fixture tool with the Popen calls that herdr makes."""

    def __init__(self, args: list[str], child: ForkChild) -> None:
        self.args: list[str] = args
        self.child: ForkChild = child
        self.returncode: int | None = None
        self.output: tuple[str, str] | None = None

    def poll(self) -> int | None:
        if self.output is None and not self.child.is_alive():
            _ = self.communicate()
        return self.returncode

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        if self.output is None:
            try:
                result = self.child.result(TEST_HANG_GUARD_SECS if timeout is None else timeout)
            except TimeoutError as error:
                raise subprocess.TimeoutExpired(self.args, timeout or 0.0) from error
            self.returncode, self.output = result.returncode, (result.stdout, result.stderr)
        return self.output

    def kill(self) -> None:
        if self.child.is_alive():
            os.kill(self.child.pid, signal.SIGKILL)

    def __enter__(self) -> ForkedTool:
        return self

    def __exit__(self, *_details: object) -> None:
        _ = self.poll()


class AddShowrunnerFixture(unittest.TestCase):
    staff: StaffTestCase = StaffTestCase()
    root: Path = Path()
    state: Path = Path()
    env: dict[str, str] = {}
    on_start: dict[str, str] = {}
    herdr_overrides: dict[str, CommandResponse] = {}
    processes: list[subprocess.Popen[bytes]] = []

    fixture_root: ClassVar[Path]
    fixture_snapshot: ClassVar[Path]
    fixture_env: ClassVar[dict[str, str]]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        directory = tempfile.TemporaryDirectory(prefix="add-showrunner-test-")
        cls.addClassCleanup(directory.cleanup)
        cls.fixture_root = Path(directory.name).resolve() / "case"
        cls.fixture_snapshot = cls.fixture_root.parent / "snapshot"
        builder = cls()
        builder.root = cls.fixture_root
        builder.root.mkdir()
        builder.build_fixture()
        cls.fixture_env = builder.env.copy()
        _ = shutil.copytree(cls.fixture_root, cls.fixture_snapshot, symlinks=True)
        shutil.rmtree(cls.fixture_root)

    @override
    def setUp(self) -> None:
        socket_for = showrunners.socket_for
        self.staff = StaffTestCase()
        self.addCleanup(self.staff.doCleanups)
        self.staff.setUp()
        _ = self.enterContext(patch.object(showrunners, "socket_for", socket_for))
        # Account links, trust entries and timer records embed absolute paths.
        # Restore private files and symlinks at the seed's original path.
        self.root = self.fixture_root
        self.addCleanup(shutil.rmtree, self.root)
        _ = shutil.copytree(self.fixture_snapshot, self.root, symlinks=True)
        self.state = self.root / "stub"
        self.env = self.fixture_env.copy()
        self.env["STAFF_FILE"] = str(self.staff.staff_file)
        _ = self.enterContext(patch.object(production_doc, "GUARD_REPOSITORY", self.root / "kid-checkout"))
        _ = self.enterContext(patch.object(showrunners, "SHOWRUNNER_STATE_DIR",
                                           Path(self.env["SHOWRUNNER_STATE_DIR"])))
        self.env["HERDR_PANE_RECORD_DIR"] = str(self.staff.source_root / "panes")
        self.on_start = {}
        self.herdr_overrides = {}
        self.processes = []
        self.addCleanup(self.close_processes)
        _ = self.enterContext(private_process_registry())
        self.timer("top", PARENT_SESSION)
        _ = self.doc("kid")
        owner = staff.by_path("top")
        assert owner is not None
        _ = staff.update_current_session(owner.current_session, staff.native_id(PARENT_SESSION))
        self.live(PARENT_SESSION, "top")

    def build_fixture(self) -> None:
        self.state = self.root / "stub"
        self.state.mkdir()
        bin_path = self.root / "bin"
        bin_path.mkdir()
        for name in ("systemd-run",):
            stub = bin_path / name
            _ = stub.write_text(STUB.replace("__PYTHON__", sys.executable), encoding="utf-8")
            stub.chmod(0o755)
        for name in ("home", "sessions"):
            (self.root / name).mkdir()
        _ = (self.root / "sessions.py").write_text(SESSIONS, encoding="utf-8")
        _ = (self.root / "send.py").write_text(SEND, encoding="utf-8")
        fake = bin_path / "submitting-herdr"
        source = fixture_claude_name_lookup((SCRIPT.parents[1] / "herdr/fake_herdr.py").read_text())
        source = source.replace('responses.get("default", {"stdout": "", "code": 0})',
            'responses.get(" ".join(argv[2:4]), responses.get("default", {"stdout": "", "code": 0}))')
        source = source.replace('raise SystemExit(main(sys.argv[1:]))', 'raise SystemExit(submitting_main(sys.argv[1:]))')
        hook = r'''def submitting_main(argv):
    if argv[2:4] == ["pane", "process-info"]:
        pid = int(os.environ["FAKE_CLAUDE_PID"])
        path = Path(os.environ["FAKE_HERDR_RESPONSES"])
        responses = json.loads(path.read_text())
        pane_shell = Path(os.environ["STUB_STATE"]) / "pane-shell"
        shell = int(pane_shell.read_text()) if pane_shell.exists() else 998040
        agent_stat = Path(os.environ["HERDR_PROC"]) / str(pid) / "stat"
        live = agent_stat.exists() and int(agent_stat.read_text().rsplit(")", 1)[1].split()[1]) == shell
        foreground = pid if live else shell
        command = "claude" if live else "zsh"
        responses[" ".join(argv)] = {"code": 0, "stdout": json.dumps({"result": {"process_info": {
            "shell_pid": shell, "foreground_process_group_id": foreground,
            "foreground_processes": [{"pid": foreground, "name": command, "argv": [command]}]}}})}
        from scripts.lib.atomic_file import write_text_atomic
        write_text_atomic(path, json.dumps(responses))
    result = main(argv)
    if result == 0 and argv[2:4] == ["workspace", "create"]:
        with open(Path(os.environ["FIXTURE_CHECKOUT"]) / "scripts/lib/package_root.py") as package_root:
            exec(package_root.read(), {"__file__": package_root.name})
        from scripts.production.fake_unit_host import process
        from scripts.lib.atomic_file import write_text_atomic
        root = Path(os.environ["HERDR_PROC"])
        shell = max(int(item.name) for item in root.iterdir() if item.name.isdecimal()) + 1
        process(os.environ, shell, 1, ["zsh"], {"HERDR_SESSION": argv[1], "HERDR_PANE_ID": "w1:p1"})
        write_text_atomic(Path(os.environ["STUB_STATE"]) / "pane-shell", str(shell))
    if result == 0 and argv[2:4] == ["pane", "run"] and " exec-claude --prepared " in argv[5]:
        with open(Path(os.environ["FIXTURE_CHECKOUT"]) / "scripts/lib/package_root.py") as package_root:
            exec(package_root.read(), {"__file__": package_root.name})
        from scripts.production.staff_test_support import record_fixture_claude_start
        from scripts.production.add_unit_test_support import fixture_claude_ready, record_fixture_claude_arguments
        from scripts.production.fake_unit_host import private_process_registry, process
        from scripts.lib.atomic_file import write_text_atomic
        from scripts.message import sessions
        arguments = record_fixture_claude_arguments(argv)
        if "--session-id" in arguments:
            os.environ.setdefault("FAKE_CLAUDE_SESSION_ID", arguments[arguments.index("--session-id") + 1])
        pid = int(os.environ["FAKE_CLAUDE_PID"])
        pane_shell = Path(os.environ["STUB_STATE"]) / "pane-shell"
        shell = int(pane_shell.read_text()) if pane_shell.exists() else 998040
        pane = argv[4]
        process(os.environ, pid, shell, ["claude", *arguments],
                {"HERDR_SESSION": argv[1], "HERDR_PANE_ID": pane},
                started=sessions.process_start(pid) or "1")
        with private_process_registry():
            record_fixture_claude_start(arguments)
        registry = Path(os.environ["NOTIFIER_SESSIONS_DIR"]) / f"{pid}.json"
        identity = json.loads(registry.read_text())["sessionId"]
        response_path = Path(os.environ["FAKE_HERDR_RESPONSES"])
        responses = json.loads(response_path.read_text())
        fixture_claude_ready(responses, argv[1], pane, identity)
        write_text_atomic(response_path, json.dumps(responses))
    if result == 0 and argv[2:4] == ["agent", "prompt"]:
        from datetime import datetime, timezone
        calls = [json.loads(line) for line in Path(os.environ["FAKE_HERDR_LOG"]).read_text().splitlines()]
        session_id = json.loads((Path(os.environ["NOTIFIER_SESSIONS_DIR"]) /
                                (os.environ["FAKE_CLAUDE_PID"] + ".json")).read_text())["sessionId"]
        config = next(value.split("=", 1)[1] for row in reversed(calls) for value in row
                      if row[:2] == argv[:2] and value.startswith("CLAUDE_CONFIG_DIR="))
        path = Path(config) / "projects/fixture" / (session_id + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as transcript:
            transcript.write(json.dumps({"type": "user", "timestamp": datetime.now(timezone.utc).isoformat(),
                                        "message": {"role": "user", "content": argv[-1]}}) + "\n")
    return result

'''
        source = source.replace('if __name__ == "__main__":', hook + 'if __name__ == "__main__":')
        write_python_tool(fake, source)
        self.on_start = {}
        self.herdr_overrides = {}
        self.processes = []
        self.env = {**{key: value for key, value in os.environ.items() if not key.startswith("CLAUDE_")},
                    "HERDR_PLATFORM": "linux",
                    "HOME": str(self.root / "home"), "STUB_STATE": str(self.state),
                    "PATH": str(bin_path) + os.pathsep + os.environ.get("PATH", ""),
                    "HERDR_BIN": str(fake),
                    "SYSTEMD_RUN": str(fake),
                    "SYSTEMCTL": str(fake),
                    "HERDR_PROC": str(self.root / "proc"),
                    "FAKE_HERDR_LOG": str(self.state / "herdr.jsonl"),
                    "FAKE_HERDR_RESPONSES": str(self.state / "herdr-responses.json"),
                    "NOTIFIER_STATE_DIR": str(self.root / "notifier"),
                    "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions"),
                    "SHOWRUNNER_STATE_DIR": str(self.root / "showrunner"),
                    "SHOWRUNNERS_SESSIONS": str(self.root / "sessions.py"),
                    "SHOWRUNNERS_SEND": str(self.root / "send.py"), "TEST_SENT": str(self.root / "sent.jsonl"),
                    # The parent runs the command, so its own session and account are in the caller's environment.
                    "CODEX_THREAD_ID": PARENT_SESSION,
                    "CLAUDE_CODE_SESSION_ID": PARENT_SESSION, "CLAUDE_CONFIG_DIR": str(self.root / "unit-account"),
                    "ADD_SHOWRUNNER_WAIT_S": "0", "ADD_SHOWRUNNER_POLL_S": "0.01",
                    "ADD_SHOWRUNNER_CLAUDE_JSON": str(self.root / "claude.json")}
        # The folders these tests start sessions in are trusted; the trust tests change that.
        self.trust(self.root, self.root / "kid-checkout", self.root / "elsewhere")
        home = Path(self.env["HOME"])
        (home / ".claude").mkdir()
        _ = (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "main@example.invalid"}}))
        notes = home / "notes"
        notes.mkdir()
        self.env["AGENT_NOTES_DIR"] = str(notes)
        with patch.dict(os.environ, self.env):
            write_claude_account("claude2", "main@example.invalid", 1, datetime.now(timezone.utc) + timedelta(days=2))
        _ = self.configure_groups()
        _ = self.doc("kid")
        write_guard_proof(self.root, Path(self.env["SHOWRUNNER_STATE_DIR"]), self.root / "kid-checkout")

    def configure_groups(self, *, units: str = "claude2", showrunners: str = "claude2") -> Path:
        path = Path(self.env["HOME"]) / ".local/state/accounts/groups.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({"units": units, "showrunners": showrunners}))
        return path

    def trust(self, *folders: Path, extra: dict[str, object] | None = None) -> None:
        """The showrunner account's config, trusting exactly `folders`, with `extra` fields beside them."""
        projects = {str(folder.resolve()): {"hasTrustDialogAccepted": True, "allowedTools": ["SECRET-TOOL"]}
                    for folder in folders}
        _ = (self.root / "claude.json").write_text(json.dumps({**(extra or {}), "projects": projects}), encoding="utf-8")

    def doc(self, production_name: str) -> Path:
        main = self.root / f"{production_name}-checkout"
        legacy = production_name == "top"
        path = (self.root / f"{production_name}-production.md" if legacy else
                main / f"{production_name}-production{LIVE_DOCUMENT_SUFFIX}")
        if not path.exists():
            main.mkdir(exist_ok=True)
            checkout = main
            log = f"docs/plans/{production_name}-log.md"
            fields: list[str] = []
            if not legacy:
                checkout = self.root / f"{production_name}-integration"
                for command in (
                    ("init", "-qb", "main"),
                    ("commit", "--allow-empty", "-qm", "Create fixture repository"),
                    ("worktree", "add", "-qb", production_name, str(checkout), "main"),
                ):
                    _ = subprocess.run(["git", "-C", str(main), "-c", "user.name=Fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "-c", "core.hooksPath=/dev/null", *command], check=True, capture_output=True)
                with (main / ".git/info/exclude").open("a", encoding="utf-8") as excluded:
                    _ = excluded.write(f"\n/*{LIVE_DOCUMENT_SUFFIX}\n/{log}\n")
                fields = [f"- **Repository:** `{main}`", f"- **{MERGE_CHECKOUT_FIELD}:** `{main}`"]
            _ = path.write_text("\n".join([
                f"# {production_name}", "", f"- **Merge branch:** `{production_name}`",
                f"- **Showrunner checkout:** `{checkout}`", *fields,
                f"- **Log:** `{log}`", "- **User zone:** America/Los_Angeles",
                "- **Updates:** every 15 minutes", ""]),
                encoding="utf-8")
        return path

    def timer_conf(self, production_name: str) -> Path:
        _ = self.doc(production_name)
        row = staff.by_path(production_name)
        identity = row.id if row is not None else self.env["FAKE_CLAUDE_SESSION_ID"]
        return self.root / "notifier" / f"showrunner-{identity}" / "conf"

    def timer_text(self, production_name: str, session: str) -> str:
        return f"TARGET=session:{session}\nCHECK=zsh /x/production_check.sh {production_name}\n"

    def timer(self, production_name: str, session: str) -> None:
        _ = fixture_member("showrunner", name=production_name, runtime_id=session,
                           doc=staff.LiveDoc(remote.local_machine(), self.doc(production_name)))
        self.timer_conf(production_name).parent.mkdir(parents=True, exist_ok=True)
        _ = self.timer_conf(production_name).write_text(self.timer_text(production_name, session), encoding="utf-8")

    def close_processes(self) -> None:
        for process in self.processes:
            process.terminate()
            _ = process.wait(timeout=TEST_HANG_GUARD_SECS)
            if process.stdin is not None:
                process.stdin.close()

    def record(self, session: str, name: str = "") -> tuple[str, str]:
        """Create a private record for a live session."""
        process = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
                                   stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.processes.append(process)
        native_claude(self.env, process.pid, kernel_process=True)
        return (str(self.root / "sessions" / f"{process.pid}.json"),
                json.dumps({"pid": process.pid, "procStart": sessions.process_start(process.pid),
                            "name": name or f"{session}-name", "sessionId": session, "updatedAt": 1,
                            "messagingSocketPath": str(self.root / f"{session}.sock")}))

    def live(self, session: str, name: str = "") -> None:
        path, text = self.record(session, name)
        _ = Path(path).write_text(text, encoding="utf-8")

    def starts(self, session: str, *, registers: str = "") -> None:
        """The started session comes up as `session`, and registers `registers`'s update timer when named."""
        path, text = self.record(session, registers)
        self.env["FAKE_CLAUDE_PID"] = Path(path).stem
        self.env["FAKE_CLAUDE_SESSION_ID"] = session
        self.on_start[path] = text
        if registers:
            self.on_start[str(self.timer_conf(registers))] = self.timer_text(registers, session)
        for destination in self.on_start:
            Path(destination).parent.mkdir(parents=True, exist_ok=True)
        if registers and not self.timer_conf(registers).exists():
            # Fake herdr writes files into existing folders. Before launch this
            # timer belongs to an ended session, so it does not claim the child.
            _ = self.timer_conf(registers).write_text(self.timer_text(registers, "not-started"))

    def sent_to(self) -> list[str]:
        path = self.root / "sent.jsonl"
        if not path.exists():
            return []
        sent = [cast(list[str], json.loads(line)) for line in path.read_text(encoding="utf-8").splitlines()]
        return [arguments[arguments.index("--to") + 1] for arguments in sent]

    def run_command(self, production_name: str, *extra: str, cwd: Path | None = None,
                    subprocess_cli: bool = False) -> subprocess.CompletedProcess[str]:
        doc = self.doc(production_name)
        owner = staff.by_path(production_name)
        if "--resume" in extra and "--cwd" in extra and owner is None:
            owner = fixture_member("showrunner", name=production_name,
                                   runtime_id=extra[extra.index("--resume") + 1],
                                   doc=staff.LiveDoc(remote.local_machine(), doc))
        if owner is not None:
            _ = self.env.setdefault("FAKE_CLAUDE_SESSION_ID", owner.current_session)
        self.prepare_herdr(production_name)
        creation = ["--doc", str(doc)] if owner is None else []
        return self.invoke(["--production", production_name, *creation, "--model", "opus", "--effort", "high", *extra],
                           cwd=cwd, subprocess_cli=subprocess_cli)

    def invoke(self, arguments: list[str], *, cwd: Path | None = None,
               subprocess_cli: bool = False) -> subprocess.CompletedProcess[str]:
        if subprocess_cli:
            bootstrap = (
                "import sys; from pathlib import Path; "
                "from scripts.production import add_showrunner, production_doc; "
                "production_doc.GUARD_REPOSITORY = Path(sys.argv[1]); "
                "raise SystemExit(add_showrunner.main(sys.argv[2:]))"
            )
            return subprocess.run([sys.executable, "-c", bootstrap, str(self.root / "kid-checkout"), *arguments],
                                  env={**self.env, "PYTHONPATH": str(SCRIPT.parents[2])},
                                  capture_output=True, text=True, check=False, cwd=cwd,
                                  timeout=TEST_HANG_GUARD_SECS)
        real_run = subprocess.run
        real_popen = cast(Callable[..., subprocess.Popen[str]], subprocess.Popen)

        def fixture_tool(command: list[str], env: Mapping[str, str] | None,
                         cwd: Path | str | None) -> Callable[[], subprocess.CompletedProcess[str]] | None:
            child_env = dict(os.environ) if env is None else dict(env)
            child_cwd = Path.cwd() if cwd is None else Path(cwd)
            executable = Path(shutil.which(command[0], path=child_env.get("PATH")) or command[0])
            script, args = executable, command[1:]
            if executable.name.startswith("python") and len(command) > 1:
                script, args = Path(command[1]), command[2:]
            if not (script.is_relative_to(self.root) and script.is_file()):
                return None
            fake = ModuleType("add_showrunner_tool_fixture")
            fake.__file__ = str(script)

            def main() -> int:
                exec(tool_code(str(script), script.read_text()), {**vars(fake), "__name__": "__main__"})
                return 0

            return lambda: invoke_cli(fake, main, args, child_env, child_cwd)

        def run(command: list[str], *, capture_output: bool = False, text: bool = False,
                check: bool = False, timeout: float | None = None, env: dict[str, str] | None = None,
                cwd: Path | str | None = None, stdout: int | None = None,
                stderr: int | None = None, input: str | None = None) -> subprocess.CompletedProcess[str]:
            tool = fixture_tool(command, env, cwd)
            if tool is not None:
                result = tool()
                if check and result.returncode:
                    raise subprocess.CalledProcessError(result.returncode, command, result.stdout, result.stderr)
                return result
            return real_run(command, capture_output=capture_output, text=text, check=check,
                            timeout=timeout, env=env, cwd=cwd, stdout=stdout, stderr=stderr, input=input)

        children = ForkChildren()

        def popen(command: list[str], *arguments: object, **options: object) -> subprocess.Popen[str] | ForkedTool:
            # A forked fixture tool runs beside the caller in its own process.
            # It can use the Python modules that the caller already loaded.
            tool = fixture_tool(command, cast(Mapping[str, str] | None, options.get("env")),
                                cast(Path | str | None, options.get("cwd")))
            if tool is None:
                return real_popen(command, *arguments, **options)
            return ForkedTool(command, children.start(lambda: run_forked_tool(tool)))

        elapsed = 0.0

        def advance(seconds: float) -> None:
            nonlocal elapsed
            elapsed += seconds

        with (children, patch.object(subprocess, "run", run), patch.object(subprocess, "Popen", popen),
              patch.object(add_showrunner, "WAIT_S", float(self.env["ADD_SHOWRUNNER_WAIT_S"])),
              patch.object(add_showrunner, "POLL_S", float(self.env["ADD_SHOWRUNNER_POLL_S"])),
              patch.object(add_showrunner, "time", SimpleNamespace(monotonic=lambda: elapsed,
                                                                  time=time.time, sleep=advance))):
            return invoke_cli(add_showrunner, lambda: add_showrunner.main(arguments), arguments,
                              self.env, cwd or Path.cwd(), production_state=True)

    def prepare_herdr(self, production_name: str) -> None:
        """Fake herdr answers a launch of `production_name`'s showrunner as a tab of the shared session, which has
        a boot unit; the agent prompt brings the session up. While the shared session is live, it holds
        a tab named `production_name`."""
        _ = self.env.setdefault("FAKE_CLAUDE_PID", "998041")
        native_claude(self.env, int(self.env["FAKE_CLAUDE_PID"]))
        _ = self.env.setdefault("FAKE_CLAUDE_SESSION_ID", fixture_runtime_id("showrunner::" + production_name))
        if (self.state / "live-agents").exists():
            path = Path(self.env["HERDR_PANE_RECORD_DIR"]) / "agents.json"
            entries = pane_launch.read(path)
            if "w1:p1" not in entries:
                owner = staff.by_path(production_name)
                options: pane_launch.LaunchOptions = {"pane_id": "w1:p1", "model": "", "remote_control": False,
                    "environment": {}, "flags_read": True, "written_at": "fixture"}
                entry = (pane_launch.StaffPaneLaunch(staff_id=owner.id, **options) if owner is not None else
                         pane_launch.NativePaneLaunch(session_id=fixture_runtime_id("open-shell:" + production_name),
                            name=production_name, cwd=str(self.root), kind="claude", **options))
                pane_launch.save(path, {**entries, "w1:p1": entry}, record=staff.snapshot())
        self.env["FIXTURE_CHECKOUT"] = str(SCRIPT.parents[2])
        sessions = [herdr.SessionEntry(name=path.name.removeprefix("live-"), running=True, default=False,
                    session_dir="/fixture", socket_path="/fixture/socket") for path in self.state.glob("live-*")]
        responses: dict[str, CommandResponse | list[CommandResponse]] = {
            "--session default session list --json": CommandResponse(code=0, stdout=json.dumps(
                herdr.SessionListResult(sessions=sessions))),
            f"--session {SHARED} status server": [CommandResponse(code=0, stdout="status: stopped\n"),
                                                 CommandResponse(code=0, stdout="status: running\n")],
            f"--user show -p FragmentPath --value herdr-{SHARED}.service": CommandResponse(
                code=0, stdout=f"{self.env['HOME']}/.config/systemd/user/herdr-{SHARED}.service\n"),
            f"--session {SHARED} workspace list": CommandResponse(
                code=0, stdout=json.dumps({"result": {"workspaces": []}})),
            f"--session {SHARED} pane list": CommandResponse(code=0, stdout=json.dumps({
                "result": {"panes": [{"pane_id": "w1:p1", "tab_id": "w1:t1", "label": production_name}]}})),
            "default": CommandResponse(code=0, stdout=json.dumps({"result": {
                "workspace": {"workspace_id": "w1"},
                "root_pane": {"pane_id": "w1:p1"}, "tab": {"tab_id": "w1:t1"}, "tabs": []}})),
        }
        write_process(self.env, 998040, 1, ["zsh"], {"HERDR_SESSION": SHARED, "HERDR_PANE_ID": "w1:p1"})
        responses[f"--session {SHARED} agent get w1:p1"] = CommandResponse(code=0, stdout=json.dumps({
            "result": {"agent": {"agent_status": "idle"}}}))
        responses[f"--session {SHARED} pane read w1:p1 --source visible --format ansi"] = CommandResponse(
            code=0, stdout="────────\n❯ \n────────")
        for suffix in ("", " resume"):
            prompt = f"/showrunner:produce {self.doc(production_name)}{suffix}"
            responses[f"--session {SHARED} agent prompt w1:p1 {prompt}"] = CommandResponse(
                code=0, stdout="", write_files={**self.on_start, str(self.state / f"live-{SHARED}"): ""})
        responses.update(self.herdr_overrides)
        confirm_tab_close(responses, SHARED, "w1:t1", Path(self.env["FAKE_HERDR_RESPONSES"]))
        _ = Path(self.env["FAKE_HERDR_RESPONSES"]).write_text(json.dumps(responses))

    def events(self, command: str) -> list[dict[str, object]]:
        path = self.state / "events.jsonl"
        if not path.exists():
            return []
        records = [cast(dict[str, object], json.loads(line)) for line in path.read_text().splitlines()]
        return [record for record in records if record["command"] == command]

    def herdr_calls(self) -> list[list[str]]:
        path = Path(self.env["FAKE_HERDR_LOG"])
        return [cast(list[str], json.loads(line)) for line in path.read_text().splitlines()] if path.exists() else []

    def started(self) -> list[str]:
        return next(row for row in self.herdr_calls() if fixture_claude_pane_launch(row))

    def claude_arguments(self) -> list[list[str]]:
        return [cast(list[str], json.loads(line)) for line in
                (self.state / "claude-arguments.jsonl").read_text().splitlines()]

    def opened(self) -> list[str]:
        return next(row for row in self.herdr_calls() if row[2:4] == ["workspace", "create"])

    def parent_of(self, production_name: str) -> str:
        return showrunner_tree.parent_of(production_name)

    def refused(self, result: subprocess.CompletedProcess[str], cause: str) -> None:
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("add_showrunner:", result.stderr)
        self.assertIn(cause, result.stderr)
        self.assertFalse(any("workspace" in row or "server" in row or "agent" in row
                             for row in self.herdr_calls()))

    def named_account(self) -> Path:
        with patch.dict(os.environ, self.env, clear=True):
            create_claude_account("claude3", "target@example.invalid")
            directory = accounts.account_dir("claude3")
            # The trust checks use a separate fixture, so selection does not expose any live home.
            _ = (directory / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "target@example.invalid"},
                "projects": {str(self.root): {"hasTrustDialogAccepted": True},
                             str(self.root / "kid-checkout"): {"hasTrustDialogAccepted": True}}}))
        _ = self.configure_groups(showrunners="claude3")
        return directory

    def resume_record(self) -> None:
        _ = (self.root / "sessions/resume.json").write_text(json.dumps({
            "pid": 991001, "procStart": "1",
            "sessionId": "cfc4564d-fed3-5803-9a4c-e3119733bb53",
            "name": "kid",
            "messagingSocketPath": "",
            "updatedAt": 1,
            "tmux": "",
        }))

    def flaky_registry(self, failures: int) -> None:
        """Once the started session registers its timer, the registry cannot be read for `failures` looks."""
        count = self.root / "registry-failures"
        _ = (self.root / "flaky_sessions.py").write_text(
            "import os, pathlib, runpy, sys\n"
            + f"count, started = pathlib.Path({str(count)!r}), pathlib.Path({str(self.state / 'live-agents')!r})\n"
            + "seen = int(count.read_text()) if count.exists() else 0\n"
            + f"if started.exists() and seen < {failures}:\n"
            + "    count.write_text(str(seen + 1))\n"
            + "    print('one or more registry files could not be read', file=sys.stderr)\n"
            + "    raise SystemExit(3)\n"
            + f"runpy.run_path({str(self.root / 'sessions.py')!r}, run_name='__main__')\n", encoding="utf-8")
        self.env["SHOWRUNNERS_SESSIONS"] = str(self.root / "flaky_sessions.py")
