"""Private copied repositories and command fakes shared by add-unit subject suites."""

from __future__ import annotations

from scripts.agents import remote

from pathlib import Path


from scripts.lib.groups_file_test_support import fixture_groups_file
from scripts.lib.test_models_registry import write_registry

from scripts.lib import names, session_folder
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.script_envelope import script_prompt
from scripts.lib.test_names import fixture_names
from scripts.lib.socket_test_support import shared_socket_directory
from scripts.lib.unit_runs_test_support import bind_private_run_roots
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.message import sessions as runtime_sessions
from scripts.message import process_identity, relay_identity, session_records
from scripts.message.process_identity import process_start as REAL_PROCESS_START

import argparse
import io
import json
import os
import shlex
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, contextmanager, redirect_stderr
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import ClassVar, cast, override
from types import ModuleType
from collections.abc import Callable, Generator, Iterator
from unittest.mock import patch

from scripts.production import add_unit
from scripts.production import staff, unit_config
from scripts.production.cli_fixture import ImmutableGitSeed, invoke_cli
from scripts.hooks import conversation_pause
from scripts.production import unit_lookup
from scripts.message import sessions
from scripts.agents import inventory
from scripts.agents import restart
from scripts.herdr.herdr import HerdrPlace
from scripts.herdr.herdr_types import HerdrFailure
from scripts.production.production_doc import Refusal, read_production
from scripts.accounts import accounts
from scripts.whoami.note_file import NumberedAccountLabel, note_name, parse_account_label
from scripts.herdr import pane_reader, herdr
from scripts.herdr.fake_herdr import CommandResponse, pane_list
from scripts.production.add_unit_fake_foreground import FAKE_CLAUDE_PID as FAKE_CLAUDE_PID, fixture_foreground as fixture_foreground
from scripts.production.fake_unit_host import confirm_tab_close, process as write_process, private_process_registry
from scripts.whoami.account_test_support import stored_room
from scripts.agents.test_support import registry_confirmation, ShutdownTestCase


# Script completion deadlines only bound hangs; startup can be slow under load.
SCRIPT = Path(__file__).with_name("add_unit.py")
REAL_HERDR_RUN_PROGRAM = pane_reader.run_program
REAL_KILL = os.kill
ATTACH_SOURCE_PID = 991004
MARKED_HERDR_PLACE = HerdrPlace("marked-herdr", "w7:p1")
SHARED = herdr.SHARED_SESSION
NO_LAUNCH_FIXTURE = add_unit.NoLabeledSession()
SUBMITTED_PROMPT = herdr.PromptSubmitted(datetime(2026, 10, 17, tzinfo=timezone.utc))
LINUX_LAUNCHER_CLI = """import runpy, sys
from unittest.mock import patch
from scripts.production.fake_unit_host import private_process_registry
from scripts.agents import remote
script = sys.argv.pop(1)
with private_process_registry(), patch.object(remote, 'local_machine', return_value='natedev'):
    runpy.run_path(script, run_name='__main__')
"""


def fixture_process_start(pid: int, *, allow_host: bool = True) -> str | None:
    """Read the fake agent generation from its private process files."""
    if pid not in (FAKE_CLAUDE_PID, ATTACH_SOURCE_PID):
        if not allow_host:
            raise AssertionError(f"unexpected process start probe for pid {pid}")
        return REAL_PROCESS_START(pid)
    try:
        fields = (Path(os.environ["HERDR_PROC"]) / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        return fields[19]
    except (OSError, KeyError, IndexError):
        return None


def fixture_process_probe(pid: int, number: int, *, allow_host: bool = True) -> None:
    """Read liveness for the private agent without signalling a host process."""
    if pid not in (FAKE_CLAUDE_PID, ATTACH_SOURCE_PID):
        if not allow_host:
            raise AssertionError(f"unexpected liveness probe for pid {pid}")
        REAL_KILL(pid, number)
        return
    if number != 0:
        raise AssertionError(f"unexpected signal to private process: {number}")
    if fixture_process_start(pid) is None:
        raise ProcessLookupError(pid)


@contextmanager
def fixture_claude_exec(root: Path, opened: Callable[[], list[str]]) -> Generator[None]:
    """Run the final Accounts launcher before the fake pane reports a Claude start."""
    from scripts.agents import member_launch

    run = herdr.Herdr.run_in_pane

    def submit(client: herdr.Herdr, pane: str, command: list[str], *, terminal: str = "", exit_marker: str = "") -> None:
        if command[1:3] == ["exec-claude", "--prepared"]:
            row = opened()
            folder = Path(row[row.index("--cwd") + 1])
            env = dict(row[i + 1].split("=", 1) for i, flag in enumerate(row) if flag == "--env")
            assert Path(env["CLAUDE_CONFIG_DIR"]).resolve().is_relative_to(root.resolve())
            program = command.index("--") + 1
            with (chdir(folder), patch.object(os, "execvpe") as execute,
                  patch.object(accounts, "_launch_member", return_value=member_launch.LaunchWithoutStaff()),
                  patch.object(session_folder, "configured_root", return_value=root / "no-session-folders")):
                try:
                    _ = accounts.exec_prepared_agent("claude", command[program], command[program + 1:], env, prepared_pane=True)
                except accounts.AccountsError as error:
                    execute.assert_not_called()
                    print(error, file=sys.stderr)
                    raise herdr.AgentExited(client.session, pane) from error
                execute.assert_called_once()
        run(client, pane, command, terminal=terminal, exit_marker=exit_marker)

    with patch.object(herdr.Herdr, "run_in_pane", submit):
        yield


def fixture_claude_pane_launch(command: list[str]) -> bool:
    return len(command) == 6 and command[2:4] == ["pane", "run"] and " exec-claude --prepared " in command[5]


def record_fixture_claude_arguments(command: list[str]) -> list[str]:
    """Record the backend arguments the helper prepares from the pane command."""
    line, separator, _ = command[5].rpartition("; then :; fi; printf ")
    words = shlex.split(line)
    assert separator and words[0] == "if" and Path(words[1]).name == "nix_env.py"
    assert words[2:4] == ["exec-claude", "--prepared"]
    program = words.index("--", 4) + 1
    assert words[program] == "claude"
    arguments = session_folder.claude_launch(words[program + 1:]).arguments
    with (Path(os.environ["STUB_STATE"]) / "claude-arguments.jsonl").open("a") as output:
        _ = output.write(json.dumps(arguments) + "\n")
    return arguments


def fixture_claude_ready(responses: dict[str, CommandResponse | list[CommandResponse]],
                         session: str, pane: str, identity: str) -> None:
    """Report the native conversation and the terminal the helper runs in."""
    prefix = f"--session {session}"
    pane_reply = responses[f"{prefix} pane list"]
    assert not isinstance(pane_reply, list)
    report = pane_list(pane_reply["stdout"], ["--session", session], [])
    panes = pane_reader.json_object(pane_reader.decode_object(report, "fixture panes")["result"], "fixture panes")
    rows = [pane_reader.json_object(item, "fixture pane") for item in pane_reader.json_items(panes["panes"], "fixture panes")]
    row = next(row for row in rows if row["pane_id"] == pane)
    row["agent_session"] = {"agent": "claude", "kind": "id", "source": "herdr:claude", "value": identity}
    responses[f"{prefix} pane list"] = CommandResponse(code=0, stdout=json.dumps({"result": panes}))
    key = f"{prefix} agent get {pane}"
    ready = {"agent": "claude", "agent_status": "idle", "terminal_id": row["terminal_id"]}
    if key not in responses:
        responses[key] = CommandResponse(code=0, stdout=json.dumps({"result": {"agent": ready}}))
    elif isinstance(reply := responses[key], dict) and reply["code"] == 0:
        report = pane_reader.json_object(pane_reader.decode_object(reply["stdout"], "fixture agent")["result"], "fixture agent")
        agent = pane_reader.json_object(report["agent"], "fixture agent")
        responses[key] = {**reply, "stdout": json.dumps({"result": {**report, "agent": {**ready, **agent}}})}


def fixture_claude_name_lookup(source: str) -> str:
    """Report an unused agent name unless a test supplies its own response."""
    return source.replace('    response = responses.get(', '''    if (len(argv) == 5 and argv[2:4] == ["agent", "get"] and ":" not in argv[4]
            and " ".join(argv) not in responses):
        return {"stdout": "", "code": 1, "stderr": json.dumps({
            "error": {"code": "agent_not_found", "message": "agent is absent"}})}
    response = responses.get(''', 1)


def fixture_agent_started(command: list[str]) -> None:
    """Publish the private agent after its start command succeeds."""
    from scripts.production.staff_test_support import record_fixture_claude_start

    session = command[1]
    pane = command[4]
    arguments = record_fixture_claude_arguments(command)
    shell = int((Path(os.environ["STUB_STATE"]) / "pane-shell").read_text())
    marks = {"HERDR_SESSION": session, "HERDR_PANE_ID": pane}
    directory = Path(os.environ["HERDR_PROC"]) / str(shell) / "cwd"
    write_process(os.environ, FAKE_CLAUDE_PID, shell, ["claude"], marks, cwd=directory.resolve())
    with patch.object(runtime_sessions, "process_start", side_effect=fixture_process_start):
        record_fixture_claude_start(arguments, remote_control=(Path(os.environ["STUB_STATE"]) / "ready").exists(),
                                   messaging_socket=os.environ["FAKE_CLAUDE_SOCKET"])
    registry = Path(os.environ["NOTIFIER_SESSIONS_DIR"]) / f"{FAKE_CLAUDE_PID}.json"
    record = cast(dict[str, str], json.loads(registry.read_text()))
    identity = record["sessionId"]
    record["messagingSocketPath"] = os.environ["FAKE_CLAUDE_SOCKET"]
    _ = registry.write_text(json.dumps(record))
    marks["CLAUDE_CODE_SESSION_ID"] = identity
    write_process(os.environ, FAKE_CLAUDE_PID, shell, ["claude"], marks, cwd=directory.resolve())
    path = Path(os.environ["FAKE_HERDR_RESPONSES"])
    responses = cast(dict[str, CommandResponse | list[CommandResponse]], json.loads(path.read_text()))
    fixture_claude_ready(responses, session, pane, identity)
    responses[f"--session {session} pane process-info --pane {pane}"] = fixture_foreground(shell)
    write_text_atomic(path, json.dumps(responses))


STUB = r'''#!/usr/bin/env python3
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys

state = Path(os.environ["STUB_STATE"])
name = Path(sys.argv[0]).name
args = sys.argv[1:]
with (state / "events.jsonl").open("a") as events:
    events.write(json.dumps({"command": name, "args": args,
                             "claude_env": sorted(key for key in os.environ if key.startswith("CLAUDE_"))}) + "\n")
if name == "systemd-run":
    raise SystemExit(subprocess.run(args[3:], check=False).returncode)
'''


class CompletedAgentCLI(subprocess.CompletedProcess[str]):
    """A fake agent command completes inside the checkout process."""

    def __enter__(self) -> CompletedAgentCLI:
        return self

    def __exit__(self, kind: object, value: object, traceback: object) -> None:
        pass

    def poll(self) -> int:
        return self.returncode

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        del timeout
        return self.stdout, self.stderr


class RemoteControlDeadlineClock:
    """Let one pending readiness poll run, then expire its launch deadline."""

    def __init__(self) -> None:
        self.readings: Iterator[float] = iter((0.0, 0.0, 10.0))
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return next(self.readings)

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def configure_test_zone() -> None:
    """The times these tests expect are Pacific; the user's zone setting must not change them."""
    unittest.enterModuleContext(patch.dict(os.environ, {"USER_ZONE": "America/Los_Angeles"}))


from scripts.production.staff_test_support import (
    StaffTestCase, fixture_runtime_id, unit_membership,
)


class ObservedUnitLaunch:
    """Validate launch identity before a test observes the spawn boundary."""

    def __init__(self, case: unittest.TestCase,
                 observe: Callable[[add_unit.UnitLaunch, str], herdr.PromptSubmitOutcome]) -> None:
        self.case: unittest.TestCase = case
        self.observe: Callable[[add_unit.UnitLaunch, str], herdr.PromptSubmitOutcome] = observe

    def __call__(self, request: add_unit.UnitLaunch, _director: add_unit.DirectorAgent,
                 prompt: str, _selected: accounts.ClaudeLaunchAccount, *, target: str = "",
                 model: str = "", autocompact_window: str = "") -> herdr.PromptSubmitOutcome:
        self.case.assertEqual(target, "claude2" if isinstance(request.session, add_unit.ResumedSession) else "")
        self.case.assertEqual((model, autocompact_window), ("", ""))
        owners = [row for row in staff.find(kind=request.production.owner.kind)
                  if row.id == request.production.owner.id]
        self.case.assertEqual(len(owners), 1)
        rows = [row for row in staff.find(kind=staff.admission_kind("unit", request.identity.session), parent=owners[0].id)
                if row.name == request.identity.session]
        self.case.assertEqual(len(rows), 1)
        row = rows[0]
        self.case.assertIsNotNone(row)
        self.case.assertEqual(row.name, request.identity.session)
        return self.observe(request, prompt)

class AddUnitTestCase(ShutdownTestCase):
    fixture_only_processes: ClassVar[bool] = False
    staff: StaffTestCase = StaffTestCase()
    production_name: str = "build-followups"
    seed: ClassVar[ImmutableGitSeed]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="AddUnitTests-seed-")))
        fixture = cls()
        # HOME is private per test; this expands to its copied checkout without
        # rewriting a tracked file (and committing/pushing it) on every setup.
        fixture.checkout = Path("~/../project-trunk")
        with patch.dict(os.environ, {"GIT_CONFIG_PARAMETERS": "'maintenance.auto=false'"}):
            cls.seed = ImmutableGitSeed.create(root, "build-followups", "Unit Test", "unit@example.invalid", {
                "docs/plans/build-followups-production.md": fixture.production_doc(),
                "docs/plans/given.md": "# Given\n",
                ".gitignore": "docs/plans/build-followups-log.md\n",
            })
        for repository in (cls.seed.checkout, cls.seed.origin):
            _ = subprocess.run(["git", "-C", str(repository), "config", "maintenance.auto", "false"],
                               capture_output=True, check=True)

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root: Path = Path()
        self.checkout: Path = Path()
        self.origin: Path = Path()
        self.doc: Path = Path()
        self.plan: Path = Path()
        self.log: Path = Path()
        self.config: Path = Path()
        self.prompt: Path = Path()
        self.state: Path = Path()
        self.bin: Path = Path()
        self.agent_config: Path = Path()
        self.pause_state: Path = Path()
        self.env: dict[str, str] = {}
        self.herdr_overrides: dict[str, CommandResponse | list[CommandResponse]] = {}

    @override
    def setUp(self) -> None:
        super().setUp()
        self.staff = StaffTestCase()
        self.addCleanup(self.staff.doCleanups)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"HERDR_PROC": str(self.root / "proc")})))
        self.staff.setUp()
        _ = self.enterContext(patch.object(names, "load_names", return_value=fixture_names()))
        process_start = partial(fixture_process_start, allow_host=not self.fixture_only_processes)
        _ = self.enterContext(patch.object(sessions, "process_start", side_effect=process_start))
        _ = self.enterContext(patch.object(runtime_sessions, "process_start", side_effect=process_start))
        if self.fixture_only_processes:
            _ = self.enterContext(patch.object(session_records, "process_start", side_effect=process_start))
            _ = self.enterContext(patch.object(process_identity, "process_start", side_effect=process_start))
            _ = self.enterContext(patch.object(relay_identity, "process_start", side_effect=process_start))
        _ = self.enterContext(private_process_registry())
        _ = self.enterContext(patch.object(os, "kill",
            side_effect=partial(fixture_process_probe, allow_host=not self.fixture_only_processes)))
        # These CLI fixtures prove launcher plumbing; transcript proof is exercised
        # through the real submit method in PromptSubmissionTests.
        def submitted(client: herdr.Herdr, pane: str, opening: herdr.OpeningPrompt,
                      _at: datetime, _timeout_ms: int) -> herdr.PromptSubmitted:
            target = opening.transcript.session_id if isinstance(opening.transcript, herdr.SessionTranscript) else ""
            _ = client.prompt(pane, opening.text, target=target)
            return herdr.PromptSubmitted(datetime.now(timezone.utc))

        _ = self.enterContext(patch.object(herdr.Herdr, "submit_opening_prompt", submitted))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")})))
        bind_private_run_roots(self, self.root)
        home_context = cast(object, self.enterContext(
            patch.dict(os.environ, {"HOME": str(self.root / "home")})
        ))
        del home_context
        self.checkout = self.root / "project-trunk"
        self.origin = self.root / "origin.git"
        self.seed.copy_to(self.checkout, self.origin)
        self.production_name = "build-followups"
        self.doc = self.checkout / "docs/plans/build-followups-production.md"
        self.plan = self.checkout / "docs/plans/given.md"
        self.log = self.checkout / "docs/plans/build-followups-log.md"
        self.config = self.root / "home/.claude/config/showrunners.json"
        self.prompt = self.root / "home/.local/state/showrunner/build-followups/prompt.txt"
        home = self.root / "home"
        (home / ".claude/config").mkdir(parents=True)
        config_root = self.root / "config"
        configuration = config_environment(config_root)
        _ = write_config_fixture(config_root / "build_folders.conf",
            f"roots.workspace={self.root / 'worktrees'}\nroots.build={self.root / 'build'}\n"
            + f"roots.build.natedev={self.root / 'build'}\n")
        copies_config = config_root / "copies.conf"
        _ = write_config_fixture(copies_config, "# range: 0.001..\ngit_timeout_seconds=10\n")
        _ = (home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"emailAddress": "owner@example.com"},
                        "projects": self.trusted_projects()}),
            encoding="utf-8",
        )
        notes = self.root / "notes"
        notes.mkdir()
        _ = (notes / "claude2.md").write_text(
            "---\nlogin: owner@example.com\nsessions: 1\n---\n",
            encoding="utf-8",
        )
        registry = home / ".claude/sessions"
        registry.mkdir()
        self.state = self.root / "stub-state"
        _ = self.state.mkdir()
        _ = (self.state / "ready").touch()
        self.bin = self.root / "bin"
        _ = self.bin.mkdir()
        for name in ("systemd-run", "claude"):
            command = self.bin / name
            _ = command.write_text(STUB, encoding="utf-8")
            _ = command.chmod(0o755)
        self.agent_config = config_root / "models.conf"
        self.pause_state = self.root / "conversation-pause"
        codex_config = self.root / "codex.toml"
        codex_cache = self.root / "models.json"
        sync_state = self.root / "catalog-sync-success"
        self.write_agent_config()
        _ = sync_state.touch()
        self.env = {**os.environ, **configuration, "HOME": str(home),
                    "HERDR_PLATFORM": "linux",
                    "TOKIO_WORKER_THREADS": "1",
                    "NOTIFIER_SESSIONS_DIR": str(registry),
                    "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
                    "STUB_STATE": str(self.state),
                    "CLAUDE_TEST_SECRET": "must-not-leak",
                    "CONVERSATION_PAUSE_STATE_DIR": str(self.pause_state),
                    "SHUTDOWN_STATE_DIR": str(self.root / "shutdown"),
                    "AGENT_NOTES_DIR": str(notes),
                    "CODEX_CONFIG_FILE": str(codex_config),
                    "CODEX_MODELS_CACHE_FILE": str(codex_cache),
                    "CODEX_CATALOG_SYNC_STATE_FILE": str(sync_state)}
        self.env["STAFF_FILE"] = str(self.staff.staff_file)
        socket_path = Path(self.enterContext(shared_socket_directory())) / "claude.sock"
        messaging = socket.socket(socket.AF_UNIX)
        self.addCleanup(messaging.close)
        messaging.bind(str(socket_path))
        self.env["FAKE_CLAUDE_SOCKET"] = str(socket_path)
        self.env["HERDR_PANE_RECORD_DIR"] = str(self.staff.source_root / "panes")
        _ = self.staff.record_production("build-followups", self.doc, log=self.log.relative_to(self.checkout))
        self.herdr_overrides = {}
        fake_path = self.bin / "fake-herdr"
        source = fixture_claude_name_lookup((SCRIPT.parents[1] / "herdr/fake_herdr.py").read_text())
        # Match a command verb when its trailing generated session id is unknown.
        source = source.replace('responses.get("default", {"stdout": "", "code": 0})',
            'responses.get(" ".join(argv[2:4]), responses.get("default", {"stdout": "", "code": 0}))')
        source = source.replace("raise SystemExit(main(sys.argv[1:]))", "raise SystemExit(submitting_main(sys.argv[1:]))")
        hook = r'''def submitting_main(argv):
    with (Path(os.environ["STUB_STATE"]) / "process.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return submit_command(argv)


def submit_command(argv):
    if argv[2:4] == ["tab", "create"]:
        from scripts.lib.atomic_file import write_text_atomic
        path = Path(os.environ["FAKE_HERDR_RESPONSES"])
        responses = json.loads(path.read_text())
        for command, response in tuple(responses.items()):
            if command.startswith("--session " + argv[1] + " ") and "w1:p1" in command:
                responses[command.replace("w1:p1", "w1:p2")] = response
        responses[" ".join(argv)] = {"code": 0, "stdout": json.dumps({"result": {
            "root_pane": {"pane_id": "w1:p2"}, "tab": {"tab_id": "w1:t2"}}})}
        inventory = json.loads(responses["--session " + argv[1] + " pane list"]["stdout"])
        inventory["result"]["panes"].append({"pane_id": "w1:p2", "tab_id": "w1:t2", "workspace_id": "w1",
            "label": argv[argv.index("--label") + 1]})
        responses["--session " + argv[1] + " pane list"] = {"code": 0, "stdout": json.dumps(inventory)}
        write_text_atomic(path, json.dumps(responses))
    if argv[2:4] == ["pane", "process-info"] and "FAKE_SHELL_PID" in os.environ:
        from scripts.production.add_unit_fake_foreground import fixture_foreground
        from scripts.lib.atomic_file import write_text_atomic
        path = Path(os.environ["FAKE_HERDR_RESPONSES"])
        responses = json.loads(path.read_text())
        responses[" ".join(argv)] = fixture_foreground(int(os.environ["FAKE_SHELL_PID"]))
        write_text_atomic(path, json.dumps(responses))
    result = main(argv)
    if result == 0 and argv[2:4] in (["workspace", "create"], ["tab", "create"]):
        from scripts.production.fake_unit_host import process
        from scripts.lib.atomic_file import write_text_atomic
        root = Path(os.environ["HERDR_PROC"])
        shell = max(int(item.name) for item in root.iterdir() if item.name.isdecimal()) + 1
        original = root / os.environ["FAKE_SHELL_PID"]
        parent = int((original / "stat").read_text().rsplit(")", 1)[1].split()[1])
        process(os.environ, shell, parent, ["zsh"],
                {"HERDR_SESSION": argv[1], "HERDR_PANE_ID": "w1:p2" if argv[2] == "tab" else "w1:p1"},
                cwd=(original / "cwd").resolve())
        write_text_atomic(Path(os.environ["STUB_STATE"]) / "pane-shell", str(shell))
    if result == 0 and argv[2:4] == ["pane", "run"] and " exec-claude --prepared " in argv[5]:
        from scripts.production.add_unit_test_support import fixture_agent_started
        fixture_agent_started(argv)
    if result == 0 and argv[2:4] == ["agent", "prompt"]:
        from datetime import datetime, timezone
        calls = [json.loads(line) for line in Path(os.environ["FAKE_HERDR_LOG"]).read_text().splitlines()]
        registry = Path(os.environ["NOTIFIER_SESSIONS_DIR"]) / (os.environ["FAKE_CLAUDE_PID"] + ".json")
        session_id = json.loads(registry.read_text())["sessionId"]
        config = next((value.split("=", 1)[1] for row in reversed(calls) for value in row
                       if row[:2] == argv[:2] and value.startswith("CLAUDE_CONFIG_DIR=")),
                      str(Path.home() / ".claude"))
        path = Path(config) / "projects/fixture" / (session_id + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"type": "user", "timestamp": datetime.now(timezone.utc).isoformat(),
                                   "message": {"role": "user", "content": argv[-1]}}) + "\n")
        if argv[4] == "w1:p2":
            from scripts.production.add_unit_fake_foreground import fixture_foreground
            from scripts.lib.atomic_file import write_text_atomic
            responses_path = Path(os.environ["FAKE_HERDR_RESPONSES"])
            responses = json.loads(responses_path.read_text())
            inventory = json.loads(responses["--session " + argv[1] + " pane list"]["stdout"])
            inventory["result"]["panes"].append({"pane_id": "w1:p2", "tab_id": "w1:t2", "workspace_id": "w1",
                "label": session_id, "agent_session": {"kind": "id", "value": session_id}})
            responses["--session " + argv[1] + " pane list"] = {"code": 0, "stdout": json.dumps(inventory)}
            responses["--session " + argv[1] + " pane process-info --pane w1:p2"] = fixture_foreground(
                int(os.environ["FAKE_SHELL_PID"]))
            write_text_atomic(responses_path, json.dumps(responses))
    return result

'''
        source = source.replace('if __name__ == "__main__":',
                                hook + 'if __name__ == "__main__":\n'
                                + f'    with open({str(SCRIPT.parents[1] / "lib/package_root.py")!r}) as package_root:\n'
                                + '        exec(package_root.read(), {"__file__": package_root.name})')
        _ = fake_path.write_text(source)
        fake_path.chmod(0o755)
        fake = str(fake_path)
        fake_module = ModuleType("add_unit_command_fake")
        fake_module.__file__ = fake
        exec(compile(source, fake, "exec"), vars(fake_module))
        fake_main = cast(Callable[[list[str]], int], fake_module.submitting_main)

        def run_herdr(argv: list[str], timeout: float = 10.0, *,
                      environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            if argv[0] != fake:
                return REAL_HERDR_RUN_PROGRAM(argv, timeout, environment=environment)

            def execute(command: list[str], *, capture_output: bool, text: bool, check: bool,
                        timeout: float, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
                self.assertTrue(capture_output and text)
                self.assertFalse(check)
                self.assertGreater(timeout, 0)
                return invoke_cli(fake_module, lambda: fake_main(command[1:]), command[1:],
                                  env, Path.cwd())

            # Keep herdr's real environment filtering and result/error handling;
            # only replace the Python stand-in's process start with its entry point.
            with patch.object(subprocess, "run", execute):
                return REAL_HERDR_RUN_PROGRAM(argv, timeout, environment=environment)

        _ = self.enterContext(patch.object(pane_reader, "run_program", run_herdr))
        if self.fixture_only_processes:
            _ = self.enterContext(patch.object(pane_reader, "session_socket_request", side_effect=self.socket_reply))
        real_popen = cast(Callable[..., subprocess.Popen[str]], subprocess.Popen)

        def spawn(argv: list[str], **options: object) -> subprocess.Popen[str] | CompletedAgentCLI:
            if argv[0] != fake:
                return real_popen(argv, **options)
            environment = cast(dict[str, str], options["env"])
            result = invoke_cli(fake_module, lambda: fake_main(argv[1:]), argv[1:], environment, Path.cwd())
            return CompletedAgentCLI(argv, result.returncode, result.stdout, result.stderr)

        _ = self.enterContext(patch.object(subprocess, "Popen", spawn))
        self.env.update({"HERDR_BIN": fake, "SYSTEMD_RUN": fake, "SYSTEMCTL": fake,
                         "HERDR_PROC": str(self.root / "proc"),
                         "FAKE_HERDR_LOG": str(self.state / "herdr.jsonl"),
                         "FAKE_HERDR_RESPONSES": str(self.state / "herdr-responses.json")})
        _ = self.env.pop("CLAUDE_CONFIG_DIR", None)
        self.configure_herdr()
        self.quota_reading("owner@example.com", 80, 7)
        with patch.dict(os.environ, self.env):
            self.assertEqual(accounts.setup("claude2"), [])
            _ = (accounts.account_dir("claude2") / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "owner@example.com"}, "projects": self.trusted_projects()}))
        _ = self.select_unit_account("claude2")
        self.prepare_herdr_launch("alpha", "docs/plans/given.md")

    def socket_reply(self, session: str, method: str, **params: object) -> dict[str, object]:
        if method != "pane.process_info":
            raise AssertionError(f"unexpected fixture socket request: {method}")
        command = f"--session {session} pane process-info --pane {params['pane_id']}"
        if shell := self.env.get("FAKE_SHELL_PID"):
            reply = fixture_foreground(int(shell))
        else:
            replies = cast(dict[str, CommandResponse | list[CommandResponse]],
                           json.loads(Path(self.env["FAKE_HERDR_RESPONSES"]).read_text()))
            reply = replies.get(command)
        if reply is None:
            raise HerdrFailure("no fixture pane process information")
        assert not isinstance(reply, list)
        return pane_reader.json_object(pane_reader.decode_object(reply["stdout"], "fixture response")["result"], "fixture result")

    def quota_reading(self, login: str, left: float, reset_days: float) -> None:
        with patch.dict(os.environ, self.env):
            stored_room(login, left, datetime.now(timezone.utc) + timedelta(days=reset_days))

    def select_unit_account(self, label: str) -> Path:
        path = fixture_groups_file(Path(self.env["HOME"]))
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({"units": label, "showrunners": "claude2"}))
        with patch.dict(os.environ, self.env):
            return accounts.account_dir(label)

    def trusted_projects(self) -> dict[str, dict[str, bool]]:
        return {str(folder): {"hasTrustDialogAccepted": True}
                for folder in (self.checkout, self.root / "prior-session", self.root / "prior session")}

    def prepare_unit_account(self, label: str) -> Path:
        directory = self.select_unit_account(label)
        parsed = parse_account_label(label)
        assert isinstance(parsed, NumberedAccountLabel)
        login = f"{parsed.tool}-{parsed.number}@example.invalid"
        with patch.dict(os.environ, self.env):
            self.assertEqual(accounts.setup(label), [])
            _ = (directory / ".claude.json").write_text(
                json.dumps({"oauthAccount": {"emailAddress": login},
                            "projects": self.trusted_projects()}),
                encoding="utf-8",
            )
            _ = (Path(self.env["AGENT_NOTES_DIR"]) / note_name(label)).write_text(
                f"---\nlogin: {login}\nsessions: 1\n---\n", encoding="utf-8"
            )
        self.quota_reading(login, 1, 2)
        return directory

    def persist_unit_account(self, directory: Path, *, session: str = "recorded-herdr", model: str = "opus") -> None:
        self.persist_herdr_unit(session, self.root)
        environment = self.root / "proc/202/environ"
        _ = environment.write_text(environment.read_text() + f"\0CLAUDE_CONFIG_DIR={directory}")
        from scripts.agents import pane_record
        with patch.object(pane_record, "RECORD_DIR", Path(self.env["HERDR_PANE_RECORD_DIR"])):
            pane_record.write(session, pane_record.launch("w1:p1", "62ccbd64-f22e-5647-b20e-7899aa39d766", str(self.root),
                {"CLAUDE_CONFIG_DIR": str(directory)},
                ["claude", "-n", "alpha", "--model", model]))
        transcript = Path(self.env["HOME"]) / ".claude/projects/project/62ccbd64-f22e-5647-b20e-7899aa39d766.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        _ = transcript.write_text(json.dumps({"type": "assistant", "message": {"model": model}}) + "\n")

    def write_agent_config(self, *, family: str = "claude", director: str = "opus:xhigh",
                           claude_set: bool = True) -> None:
        claude = f"claude:{director}" if claude_set else ""
        unit = ", ".join(profile for profile in ("codex:gpt-test:high" if family == "codex" else "", claude)
                         if profile)
        roles = {"unit": unit or None}
        if not claude_set:
            roles["showrunner"] = None
        _ = write_registry(self.agent_config, {"roles": roles})

    def production_doc(self, merge_branch: str = "build-followups") -> str:
        return ("# Production\n\n"
                f"- **Merge branch:** `{merge_branch}` — unit checkpoints merge here\n"
                "- **User zone:** America/Los_Angeles — reports use PDT\n")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        result = subprocess.run(["git", *args], cwd=cwd or self.checkout,
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, (args, result.stdout, result.stderr))
        return result.stdout.strip()

    def server_listener(self, server: Path, name: str) -> None:
        config = Path(self.env.get("XDG_CONFIG_HOME", str(Path(self.env["HOME"]) / ".config"))) / "herdr"
        table = self.root / "proc/net/unix"
        table.parent.mkdir(parents=True, exist_ok=True)
        line = f"0: 2 0 00010000 0001 01 {server.name} {config}/sessions/{name}/herdr.sock\n"
        previous = table.read_text() if table.exists() else ""
        if line not in previous:
            _ = table.write_text(previous + line)
        (server / "fd").mkdir(exist_ok=True)
        (server / "fd/3").unlink(missing_ok=True)
        (server / "fd/3").symlink_to(f"socket:[{server.name}]")

    def configure_herdr(self, request: add_unit.UnitLaunch | add_unit.NoLabeledSession = NO_LAUNCH_FIXTURE) -> None:
        """Fake herdr answers a launch as a tab of the shared session, whose server has a boot unit."""
        responses: dict[str, CommandResponse | list[CommandResponse]] = {
            "--session default session list --json": CommandResponse(code=0, stdout='{"sessions": []}'),
            f"--user show -p FragmentPath --value herdr-{SHARED}.service": CommandResponse(
                code=0, stdout=f"{self.env['HOME']}/.config/systemd/user/herdr-{SHARED}.service\n"),
            "default": CommandResponse(code=0, stdout=json.dumps({"result": {
                "workspace": {"workspace_id": "w1"},
                "root_pane": {"pane_id": "w1:p1"}, "tab": {"tab_id": "w1:t1"}, "tabs": []}})),
        }
        responses["agent get"] = CommandResponse(code=0, stdout=json.dumps({"result": {"agent": {"agent_status": "idle"}}}))
        # An already launched fixture advertises its session on subsequent CLI calls.
        sessions = [herdr.SessionEntry(name=path.name.removeprefix("herdr-live-"), running=True,
                    default=False, session_dir="/fixture", socket_path="/fixture/socket")
                    for path in self.state.glob("herdr-live-*")]
        responses["--session default session list --json"] = CommandResponse(
            code=0, stdout=json.dumps(herdr.SessionListResult(sessions=sessions)))
        if isinstance(request, add_unit.UnitLaunch):
            self.env["FAKE_CLAUDE_PID"] = str(FAKE_CLAUDE_PID)
            registry = Path(self.env["NOTIFIER_SESSIONS_DIR"]) / f"{FAKE_CLAUDE_PID}.json"
            if registry.exists():
                record = cast(dict[str, object], json.loads(registry.read_text()))
                record["bridgeSessionId"] = "session_bridge" if (self.state / "ready").exists() else ""
                _ = registry.write_text(json.dumps(record))
            parent = fixture_runtime_id("showrunner::" + request.production.name)
            self.env["FAKE_CLAUDE_SESSION_ID"] = (request.session.session_id
                if isinstance(request.session, add_unit.ResumedSession)
                else fixture_runtime_id("unit:" + parent + ":" + request.identity.session))
            name = SHARED
            title = request.identity.session
            responses[f"--session {name} status server"] = [
                CommandResponse(code=0, stdout="status: stopped\n"),
                CommandResponse(code=0, stdout="status: running\n")]
            responses[f"--session {name} workspace list"] = CommandResponse(
                code=0, stdout=json.dumps({"result": {"workspaces": []}}))
            responses[f"--session {name} pane list"] = CommandResponse(code=0, stdout=json.dumps({
                "result": {"panes": [{"pane_id": "w1:p1", "tab_id": "w1:t1", "label": title}]}}))
            responses[f"--session {name} pane read w1:p1 --source visible --format ansi"] = CommandResponse(
                code=0, stdout="────────\n❯ \n────────")
            process = self.root / "proc/102"
            server = self.root / "proc/101"
            if sessions and not any(session["name"] == name for session in sessions):
                server = self.root / "proc/103"
                process = self.root / "proc/104"
            responses[f"--session {name} pane process-info --pane w1:p1"] = CommandResponse(code=0, stdout=json.dumps({
                "result": {"process_info": {"shell_pid": int(process.name),
                    "foreground_process_group_id": int(process.name), "foreground_processes": [
                    {"pid": int(process.name), "name": "zsh", "argv": ["zsh"]}]}}}))
            if not sessions or not any(session["name"] == name for session in sessions):
                write_process(self.env, int(server.name), 1, ["herdr", "--session", name, "server"], {})
                write_process(self.env, int(process.name), int(server.name), ["zsh"],
                    {}, cwd=request.session_cwd)
            self.env["FAKE_SHELL_PID"] = process.name
            self.server_listener(server, name)
            running = CommandResponse(code=0, stdout=json.dumps(herdr.SessionListResult(sessions=[
                *[session for session in sessions if session["name"] != name],
                herdr.SessionEntry(name=name, running=True, default=False,
                                   session_dir="/fixture", socket_path="/fixture/socket")])))
            after = {**responses, "--session default session list --json": running,
                f"--session {name} pane list": CommandResponse(code=0, stdout=json.dumps({"result": {"panes": [
                    {"pane_id": "w1:p1", "tab_id": "w1:t1", "label": title,
                     "agent_session": {"agent": "claude", "kind": "id", "source": "herdr:claude",
                        "value": request.session.session_id if isinstance(request.session, add_unit.ResumedSession)
                        else self.env["FAKE_CLAUDE_SESSION_ID"]}}]}})),
                }
            responses[f"--session {name} agent prompt w1:p1 {script_prompt(add_unit.prompt_for(request))}"] = CommandResponse(
                code=0, stdout="", write_files={str(self.state / f"herdr-live-{name}"): "",
                    self.env["FAKE_HERDR_RESPONSES"]: json.dumps(after)})
        responses.update(self.herdr_overrides)
        if isinstance(request, add_unit.UnitLaunch):
            confirm_tab_close(responses, SHARED, "w1:t1", Path(self.env["FAKE_HERDR_RESPONSES"]))
        if isinstance(request, add_unit.UnitLaunch) and (self.root / "proc/202").exists():
            after_stop = {**responses, "--session default session list --json": CommandResponse(code=0, stdout='{"sessions": []}')}
            stopped_name = (self.root / "proc/201/cmdline").read_text().split("\0")[2]
            responses[f"--session {stopped_name} server stop"] = CommandResponse(code=0, stdout="",
                remove_paths=[str(self.root / "proc/202")],
                write_files={self.env["FAKE_HERDR_RESPONSES"]: json.dumps(after_stop)})
        _ = Path(self.env["FAKE_HERDR_RESPONSES"]).write_text(json.dumps(responses))

    def use_test_production(self) -> None:
        """Set the fixture production's kind before a test unit starts."""
        from scripts.production.staff_test_support import use_test_tree

        with patch.dict(os.environ, self.env):
            _ = use_test_tree(staff.showrunner_owner(self.production_name))

    def prepare_herdr_launch(self, *args: str) -> None:
        parser = argparse.ArgumentParser()
        _ = parser.add_argument("name")
        _ = parser.add_argument("remit", nargs="?")
        for flag in ("port", "resume", "attach", "cwd", "restart-note", "session-name", "host-session", "account", "config-dir", "model", "autocompact", "unit-type"):
            _ = parser.add_argument("--" + flag, type=int if flag == "port" else str)
        _ = parser.add_argument("--responsibility", action="append", default=[])
        _ = parser.add_argument("--probe", action="store_true")
        _ = parser.add_argument("--source-fallback", action="store_true")
        _ = parser.add_argument("--code-mode", action="store_true")
        _ = parser.add_argument("--timeout", type=float, default=90)
        parsed = parser.parse_args(args)
        parsed.production = self.production_name
        try:
            with patch.dict(os.environ, self.env):
                requested = add_unit.launch_request(parsed)
            launch = add_unit.UnitLaunch(production=requested.production, branch=requested.branch,
                worktree=requested.worktree, plan=requested.plan, port=requested.port,
                session=requested.session, timeout=requested.timeout, responsibilities=requested.responsibilities,
                unit_type=requested.unit_type, code_mode=requested.code_mode,
                identity=add_unit.UnitIdentity(requested.unit, requested.requested_name))
            self.configure_herdr(launch)
        except (Refusal, OSError, ValueError):
            self.configure_herdr()

    def cli(self, *args: str, timeout: float = 300, subprocess_cli: bool = False) -> subprocess.CompletedProcess[str]:
        self.prepare_herdr_launch(*args)
        arguments = ["--production", self.production_name, *args]
        if subprocess_cli:
            return subprocess.run([str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c", LINUX_LAUNCHER_CLI, str(SCRIPT), *arguments],
                                  env=self.env, capture_output=True, text=True,
                                  timeout=timeout, check=False)
        return invoke_cli(add_unit, lambda: add_unit.main(arguments), arguments,
                          self.env, self.checkout, production_state=True)

    def successful(self, *args: str, subprocess_cli: bool = False) -> subprocess.CompletedProcess[str]:
        result = self.cli(*args, subprocess_cli=subprocess_cli)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        return result

    def events(self, command: str) -> list[dict[str, object]]:
        path = self.state / "events.jsonl"
        if not path.exists():
            return []
        records = [cast(dict[str, object], json.loads(line)) for line in path.read_text().splitlines()]
        return [record for record in records if record["command"] == command]

    def herdr_calls(self) -> list[list[str]]:
        path = Path(self.env["FAKE_HERDR_LOG"])
        return [cast(list[str], json.loads(line)) for line in path.read_text().splitlines()] if path.exists() else []

    def agent_arguments(self) -> list[str]:
        return cast(list[str], json.loads((self.state / "claude-arguments.jsonl").read_text().splitlines()[0]))

    def opening_prompt(self) -> str:
        return next(row[-1] for row in self.herdr_calls() if row[2:4] == ["agent", "prompt"])

    def opened(self) -> list[str]:
        """The last workspace opened: the latest launch's."""
        return [row for row in self.herdr_calls() if row[2:4] == ["workspace", "create"]][-1]

    def pane_environment(self) -> dict[str, str]:
        row = self.opened()
        return dict(row[index + 1].split("=", 1) for index, value in enumerate(row) if value == "--env")

    def servers_started(self) -> list[list[str]]:
        """Each start of the shared session's server through its boot unit."""
        return [row for row in self.herdr_calls() if row[:2] == ["--user", "start"]]

    def launch_command(self) -> str:
        # Used by prompt-content assertions; argv and environment are checked separately.
        return shlex.join(self.agent_arguments()) + " " + shlex.quote(self.opening_prompt())

    def recorded_prompts(self, session_id: str) -> tuple[str, ...]:
        with patch.dict(os.environ, self.env):
            return conversation_pause.read_scheduled_prompts(session_id)


    def assert_director_flags(self, model: str, effort: str | None) -> None:
        command = self.launch_command()
        flags = f"--model {model}"
        if effort is not None:
            flags += f" --effort {effort}"
        self.assertIn(flags + " ", command)
        if effort is None:
            self.assertNotIn("--effort", command)

    def unit_tree(self, name: str) -> Path:
        """Return the expected unit worktree in the fixture."""
        return self.root / "worktrees/origin" / name / "worktree"

    def assert_no_launch_change(self, document: str, head: str) -> None:
        self.assertEqual(self.doc.read_text(), document)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertFalse(self.config.exists())
        self.assertFalse(self.log.exists())
        self.assertFalse((self.unit_tree("alpha")).exists())
        self.assertEqual(self.servers_started(), [])


    def repository_state(self) -> tuple[str, str, str]:
        """The production doc, every branch with its commit, and every worktree with its branch."""
        return (self.doc.read_text(), self.git("for-each-ref", "refs/heads"),
                self.git("worktree", "list", "--porcelain"))

    def commit_row_off_the_naming_pattern(self, *, session_id: str = "62ccbd64-f22e-5647-b20e-7899aa39d766") -> Path:
        """Unit `trunk` as seen live: neither its staff worktree nor its branch is what the naming pattern gives."""
        worktree = self.root / "tool-based-ui-trunk"
        _ = self.git("worktree", "add", str(worktree), "-b", "init/catalyst-trunk")
        with patch.dict(self.env, {"FAKE_RESTORED_SESSION_ID": session_id}):
            _ = self.prepare_restored_worktree("trunk", worktree)
        return worktree

    def prepare_restored_worktree(self, name: str, worktree: Path, *,
                                  branch: str = "alpha-worktree",
                                  plan: str = "docs/plans/given.md") -> staff.StaffRow:
        """Record the existing location and file a scheduled restore must keep."""
        if not worktree.exists():
            _ = self.git("worktree", "add", str(worktree), "-b", branch)
        with patch.dict(os.environ, self.env):
            row = unit_membership(self.production_name, name)
            identity = self.env.get("FAKE_RESTORED_SESSION_ID", "62ccbd64-f22e-5647-b20e-7899aa39d766")
            if row.current_session != identity:
                row = staff.update_current_session(row.current_session, staff.native_id(identity))
            row = staff.set_worktree(row.id, staff.PresentWorktree(remote.local_machine(), worktree), expected=row.worktree)
            config_plan = (unit_config.StandbyPlan() if plan == "standby"
                           else unit_config.PlanFile(Path(plan)))
            _ = unit_config.write(worktree, unit_config.UnitConfig(config_plan, unit_config.NoAppPort(), ()))
        return row

    def run_with_labeled_session(
        self,
        claude: unit_lookup.Claude,
        *,
        already_labeled: bool = True,
        place: unit_lookup.Place = MARKED_HERDR_PLACE,
        outcome: herdr.PromptSubmitOutcome = SUBMITTED_PROMPT,
    ) -> tuple[int, str, list[list[str]], int, int]:
        request = add_unit.UnitLaunch(
            production=read_production(self.production_name),
            identity=add_unit.UnitIdentity("alpha", "alpha"),
            branch="alpha-worktree",
            worktree=self.unit_tree("alpha"),
            plan=add_unit.PlanGiven(Path("docs/plans/given.md")),
            port=add_unit.OmittedCell(),
            session=add_unit.NewSession(),
            timeout=1.0,
        )
        marked = unit_lookup.LabeledSession("alpha", claude, place, identity=unit_lookup.LiveSession(unit_membership(self.production_name, "alpha").current_session))
        launched = (marked if already_labeled else unit_lookup.LabeledSession("alpha", claude, HerdrPlace(SHARED, "w1:p1"), identity=unit_lookup.LiveSession(unit_membership(self.production_name, "alpha").current_session)))
        ready = add_unit.ReadyToLaunch(
            request,
            # A rerun or restore reuses a row. Only a fresh launch has no row.
            add_unit.ExistingUnitRow("docs/plans/given.md", request.worktree, request.branch)
            if already_labeled else add_unit.NoUnitRow(),
            add_unit.DirectorAgent("opus", add_unit.DefaultEffort()),
        )
        # These launcher tests replace worktree creation and preflight. Supply
        # their real admission inputs before intercepting launcher commands.
        if not request.worktree.exists():
            _ = self.git("worktree", "add", "-b", request.branch, str(request.worktree), "build-followups")
        with patch.dict(os.environ, self.env):
            row = unit_membership(self.production_name, request.unit_id)
            _ = staff.set_worktree(row.id, staff.PresentWorktree(remote.local_machine(), request.worktree), expected=row.worktree)
            _ = unit_config.write(request.worktree, unit_config.UnitConfig(
                unit_config.PlanFile(Path("docs/plans/given.md")), unit_config.NoAppPort(), ()))
        git_run = subprocess.run
        commands: list[list[str]] = []
        launches: list[str] = []


        def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if command[0] == "git":
                cwd = kwargs.get("cwd")
                assert cwd is None or isinstance(cwd, (str, Path))
                return git_run(command, cwd=cwd, capture_output=True, text=True, check=False)
            if command[:2] == ["bash", "-c"] and command[3:4] == ["launch-settings"]:
                return git_run(command, input=cast(str, kwargs["input"]), env=cast(dict[str, str], kwargs["env"]),
                               capture_output=True, text=True, check=False)
            if "show-options" in command:
                return subprocess.CompletedProcess(command, 0, "", "")
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")

        def launch(_request: add_unit.UnitLaunch, prompt: str) -> herdr.PromptSubmitOutcome:
            launches.append(prompt)
            return outcome

        error = io.StringIO()
        with (
            patch.object(add_unit, "launch_request", return_value=request),
            patch.object(add_unit, "preflight", return_value=ready),
            patch.object(
                add_unit,
                "launched_unit",
                return_value=(add_unit.LabeledSessionFound(marked) if already_labeled else add_unit.NoLabeledSession()),
            ),
            patch.object(herdr, "live_sessions", return_value=[]),
            patch.object(add_unit, "write_stub") as write_stub,
            patch.object(add_unit, "commit_unit"),
            patch.object(add_unit, "ensure_worktree"),
            patch.object(add_unit, "launch_session", side_effect=ObservedUnitLaunch(self, launch)),
            patch.object(add_unit, "wait_for_remote_control", return_value=launched) as wait,
            patch.object(add_unit, "record"),
            patch.object(subprocess, "run", side_effect=run),
            patch.dict(os.environ, self.env),
            redirect_stderr(error),
        ):
            arguments = ["--production", self.production_name, "alpha", "unused"]
            result = add_unit.main(arguments)
        if result == 0:
            wait.assert_called_once_with(request)
        return result, error.getvalue(), commands, len(launches), write_stub.call_count

    def write_resume_registry_record(self, proc_start: str) -> None:
        self.write_source_registry_record(os.getpid(), proc_start)

    def write_source_registry_record(self, pid: int, proc_start: str) -> None:
        registry = Path(self.env["NOTIFIER_SESSIONS_DIR"])
        _ = (registry / f"{pid}.json").write_text(json.dumps({
            "pid": pid, "sessionId": "62ccbd64-f22e-5647-b20e-7899aa39d766", "name": "postmaster",
            "messagingSocketPath": self.env["FAKE_CLAUDE_SOCKET"], "updatedAt": 1, "procStart": proc_start,
            "bridgeSessionId": "session_bridge",
        }))

    def prepare_attach(self, *, after_stop: tuple[int, ...] = (), after_launch: tuple[int, ...] = (202,),
                       timeout: bool = False) -> tuple[Path, list[str]]:
        prior = self.root / "prior-session"
        prior.mkdir()
        write_process(self.env, ATTACH_SOURCE_PID, 0, ["claude"], {})
        with patch.dict(os.environ, self.env):
            started = fixture_process_start(ATTACH_SOURCE_PID)
        assert started is not None
        self.write_source_registry_record(ATTACH_SOURCE_PID, started)
        source = inventory.ListedSession("62ccbd64-f22e-5647-b20e-7899aa39d766", ATTACH_SOURCE_PID, started, "postmaster", "top-level",
                                         self.root / "home/.claude", "owner@example.com", "", "")
        _ = self.enterContext(patch.object(inventory, "listing", return_value=[source]))
        document, head = self.doc.read_text(), self.git("rev-parse", "HEAD")
        trace: list[str] = []
        stopped = False
        launched = False
        launch_session = add_unit.launch_session

        def launch(request: add_unit.UnitLaunch, director: add_unit.DirectorAgent, prompt: str,
                   selected: accounts.ClaudeLaunchAccount, *, target: str = "", model: str = "",
                   autocompact_window: str = "") -> herdr.PromptSubmitOutcome:
            nonlocal launched
            trace.append("launch")
            launched = True
            return launch_session(request, director, prompt, selected, target=target, model=model,
                                  autocompact_window=autocompact_window)

        from scripts.agents import stop_resume
        def stop(identity: str) -> stop_resume.Stopped | stop_resume.StopFailed:
            nonlocal stopped
            self.assertEqual(identity, "62ccbd64-f22e-5647-b20e-7899aa39d766")
            self.assert_no_launch_change(document, head)
            self.assertEqual([row for row in self.herdr_calls() if fixture_claude_pane_launch(row)], [])
            trace.append("stop")
            if timeout:
                return stop_resume.StopFailed(identity, "fixture stop failed")
            (Path(self.env["NOTIFIER_SESSIONS_DIR"]) / f"{ATTACH_SOURCE_PID}.json").unlink()
            stopped = True
            return stop_resume.Stopped(identity, ATTACH_SOURCE_PID)

        def processes(_identity: str) -> sessions.SessionProcesses:
            return sessions.SessionProcesses(after_launch if launched else after_stop if stopped else (ATTACH_SOURCE_PID,))

        _ = self.enterContext(patch.object(stop_resume, "stop", side_effect=stop))
        _ = self.enterContext(patch.object(add_unit, "launch_session", side_effect=launch))
        _ = self.enterContext(patch.object(sessions, "session_processes", side_effect=processes))
        _ = self.enterContext(patch.object(sessions, "process_liveness", return_value=sessions.SessionNotLive()))
        _ = self.enterContext(patch.object(restart, "wait_for_confirmation", return_value=registry_confirmation(frozenset({"62ccbd64-f22e-5647-b20e-7899aa39d766"}))))
        return prior, trace

    def persist_herdr_unit(self, name: str, cwd: Path) -> None:
        row = unit_membership(self.production_name, "alpha")
        row = staff.update_current_session(row.current_session, staff.native_id("62ccbd64-f22e-5647-b20e-7899aa39d766"))
        row = staff.set_worktree(row.id, staff.PresentWorktree(remote.local_machine(), self.unit_tree("alpha")), expected=row.worktree)
        stopped = add_unit.LabeledSessionFound(unit_lookup.LabeledSession(
            "alpha", unit_lookup.ClaudeNotRunning(), HerdrPlace(name, "w2:p1"),
            identity=unit_lookup.LiveSession(row.current_session)))
        launched_unit = add_unit.launched_unit

        def observed(request: add_unit.UnitLaunch | add_unit.RequestedUnitLaunch) -> add_unit.LabeledSessionFound | add_unit.NoLabeledSession:
            if not (self.root / "proc" / str(FAKE_CLAUDE_PID)).exists():
                return stopped
            return launched_unit(request)

        _ = self.enterContext(patch.object(add_unit, "launched_unit", side_effect=observed))
        for pid, parent, arguments in ((201, 1, ["herdr", "--session", name, "server"]), (202, 201, ["zsh"])):
            process = self.root / "proc" / str(pid)
            process.mkdir(parents=True)
            _ = (process / "stat").write_text(f"{pid} (fixture) S {parent} 0")
            _ = (process / "cmdline").write_bytes("\0".join(arguments).encode())
            _ = (process / "environ").write_text("HERDR_PANE_ID=w2:p1" if pid == 202 else "")
            (process / "cwd").symlink_to(cwd)
        self.server_listener(self.root / "proc/201", name)
        (Path(self.env["HOME"]) / ".claude/sessions").mkdir(exist_ok=True)
        self.herdr_overrides["--session default session list --json"] = CommandResponse(code=0, stdout=json.dumps(herdr.SessionListResult(sessions=[
                herdr.SessionEntry(name=name, running=True, default=False, session_dir="/fixture", socket_path="/fixture/socket")])))
        self.herdr_overrides[f"--session {name} pane list"] = CommandResponse(code=0, stdout=json.dumps({
            "result": {"panes": [{"pane_id": "w2:p1", "workspace_id": "w2", "label": "alpha"}]}}))
        self.herdr_overrides[f"--session {name} server stop"] = CommandResponse(code=0, stdout="", remove_paths=[str(self.root / "proc/202")])

    def set_unit_autocompact(self, value: str, *flags: str) -> subprocess.CompletedProcess[str]:
        """A running unit's window, set as live: its row off the naming pattern and its plan since changed."""
        prior = self.root / "prior-session"
        prior.mkdir(exist_ok=True)
        return self.successful("trunk", "docs/plans/other.md", "--resume", "3001165e-ca76-59c2-9490-878224585fad",
                               "--cwd", str(prior), "--autocompact", value, *flags)
