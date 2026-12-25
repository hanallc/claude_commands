"""Worker operations preserve native identity and proved pane ownership."""
from __future__ import annotations

from scripts.berth import work_name
from scripts.direct import pass_record as pass_recorder

import io
import json
import fcntl
import math
import os
import pty
import select
import shutil
import sys
import time
import subprocess
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from dataclasses import replace
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Literal, cast, final, override
from unittest.mock import ANY, MagicMock, call, patch
from weakref import finalize

from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import fake_unit_host, staff, test_holds, worker_admission
from scripts.production.production_doc import EnrolledPaths
from scripts.herdr import herdr_types
from scripts.agents import member_launch, pane_record, remote, restart, shutdown_record, stop_resume
from scripts.agents.stop_results import SourceReleased
from scripts.production.staff_test_support import (
    FixtureMachine, StaffTestCase, create_staff_launch_claude_account, fixture_member, fixture_runtime_id,
    fixture_session, fixture_worker,
)
from scripts.lib import conf as lib_conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.probe_session import PROBE_ENV
from scripts.lib import file_lock, models_registry, process_start, unit_runs
from scripts.lib.conf_fixture import write_session_retries_fixture
from scripts.lib.groups_file_test_support import checked_groups_file, fixture_groups_file
from scripts.message import sessions
from scripts.message.codex_test_support import write_codex_account
from scripts.whoami import quota_state
from scripts.lib.test_hang_guard import LauncherHangGuard, TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import claude_catalog_environment, write_registry
from scripts.accounts import accounts, moves, role_map
from scripts.whoami import agent_accounts, note_file
from scripts.herdr import pane_reader, foreground_test_support, herdr, pane_end, pane_launch, pane_starts, worker_panes
from scripts.direct import progress_history
from scripts.agents import detached_run_process, detached_runs, worker_lifecycle
from scripts.herdr.missing_binary import MISSING_HERDR_BIN

LAUNCH_PREPARED_AGENT = herdr.launch_prepared_agent
# Fixture pids start at the Linux PID_MAX_LIMIT, above the macOS limit too, so no live process can have one.
# A lower fixture pid can match a live process under load, and a read of its start then succeeds.
FIXTURE_PID_BASE = 4_194_304
type LaunchConfiguration = member_launch.ConfiguredLaunch | member_launch.LaunchWithoutStaff


def prepare_recorder_history(path: Path) -> Path:
    """Create the recorder history file if it is absent."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)
    return path


def final_reply(row: staff.StaffRow, message: str = "The conversation is complete.") -> None:
    """Give an idle worker its final transcript reply."""
    backend = staff.backend(row)
    assert isinstance(backend, (staff.CodexBackend, staff.ClaudeBackend))
    source = worker_admission.transcript_source(row, backend)
    entry = ({"type": "event_msg", "payload": {"type": "agent_message", "message": message}}
             if isinstance(backend, staff.CodexBackend) else
             {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": message}]}})
    write_text_atomic(source, json.dumps(entry) + "\n")


def idle_transcript(row: staff.StaffRow) -> None:
    """Add a final reply when the idle fixture has no conversation yet."""
    backend = staff.backend(row)
    if isinstance(backend, staff.BackendUnavailable):
        return
    source = worker_admission.transcript_source(row, backend)
    if not any(worker_admission.transcript_entries(source, set())):
        final_reply(row)


@contextmanager
def live_detached_run(run: Path, row: staff.StaffRow) -> Generator[None]:
    """Keep one scratch run live through its real supervisor evidence."""
    path = run / "detached_runs" / (row.name + ".json")
    guard = LauncherHangGuard("detached run fixture startup")
    script = "import sys; print('ready', flush=True); sys.stdin.read()"
    with subprocess.Popen([sys.executable, "-c", script, "detached_runs.py", "supervise", str(path)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as supervisor:
        try:
            assert supervisor.stdout is not None
            if not select.select([supervisor.stdout], [], [], guard.remaining())[0]:
                raise TimeoutError("the fixture supervisor did not start")
            if supervisor.stdout.readline() != "ready\n":
                raise RuntimeError("the fixture supervisor did not report readiness")
            record: detached_runs.RunRecord = {
                "worker": row.name, "staff_id": row.id, "run_id": row.name, "log": str(path.with_suffix(".log")),
                "status": "running", "pid": supervisor.pid, "command": ["true"], "label": "private verification",
                "started_at": time.time(), "session_dir": str(run), "director_dir": str(run), "done_message_file": "",
            }
            write_text_atomic(path, json.dumps(record))
            yield
        finally:
            try:
                _ = supervisor.communicate(timeout=TEST_HANG_GUARD_SECS)
            except subprocess.TimeoutExpired:
                supervisor.kill()
                raise


CODEX_EMPTY_INPUT_SCREEN = "› \n"
CODEX_RECAP = """  Your 2026 Codex Recap

› Watch now
  Don’t ask again for 2026

  ↑↓ choose · enter select · esc dismiss · type to continue"""


@final
class PaneWorld(herdr.Herdr):
    """A private pane server supplies process facts to the real shared scan."""

    def __init__(self) -> None:
        with patch.dict(os.environ, {"HERDR_BIN": MISSING_HERDR_BIN}):
            super().__init__("agents")
        self.process_directory = TemporaryDirectory(prefix="pane-world-proc-")
        self.process_cleanup = finalize(self, self.process_directory.cleanup)
        self.locations: dict[str, dict[str, object]] = {}
        self.processes: dict[int, pane_reader.NativeAgentProcess] = {}
        self.foreground: dict[str, tuple[int, str, list[str]]] = {}
        self.shells: dict[str, int] = {}
        self.exiting_panes: set[str] = set()
        self.used_panes: set[str] = set()
        self.unknown: dict[str, str] = {}
        # The visible screen of each pane; a Codex pane shows an empty input box until a test sets one.
        self.screens: dict[str, str] = {}
        self.commands: list[tuple[str, ...]] = []
        self.reads: list[tuple[str, ...]] = []
        self.process_reads: list[str] = []
        self.launches: list[herdr.ExistingPane | herdr.SplitPane] = []
        self.launch_directories: list[Path] = []
        self.launch_timeouts: list[int] = []
        self.agent_names: list[str] = []
        self.stops: list[str] = []
        self.signals: list[tuple[int, int]] = []
        self.stop_deadlines: list[float] = []
        self.closed: list[tuple[str, str]] = []
        self.requests: list[tuple[str, list[str], dict[str, str]]] = []
        self.outcome: herdr.PromptSubmissionNotRequired | herdr.PromptNotSubmitted = herdr.PromptSubmissionNotRequired()
        self.interrupt = ""
        self.fresh_launches: dict[str, int] = {}
        self.layouts: dict[str, dict[str, object]] = {}
        self.layout_changes: list[tuple[str, float]] = []
        self.unreadable = False
        self.unreadable_environment: set[int] = set()
        self.first_turn_timeout = False
        self.turn_end_status = herdr.AgentStatus.DONE
        self.report_reads_before_publish = 0
        self.report_reads_at_wait: list[int] = []
        self.disappear_after_launch = False
        self.publish_claude_start = True

    def setup(self, test: StaffTestCase) -> None:
        """Install shared accounts, configuration, and process facts."""
        config = test.root / "conf"
        config.mkdir()
        write_session_retries_fixture(config)
        write_text_atomic(config / "direct.conf", "# range: 0.1..0.9\nworker_split_ratio=0.667\n"
                          + "# whole: 1..\nunit_compact_above_tokens=43000\n"
                          + "# range: 1..1800\nworker_compact_seconds=300\n"
                          + "worker_first_turn_text=Reply with ready. Do not use tools.\n"
                          + "# range: 1..600\nworker_first_turn_seconds=120\n"
                          + "# range: 0.01..600\nworker_publish_lock_seconds=15\n"
                          + "# range: 1..600\npane_agent_start_seconds=90\n")
        _ = write_config_fixture(config / "shutdown.conf",
            "stop_grace_seconds=2\nkill_grace_seconds=2\nworker.stop_attempts=2\n")
        _ = write_config_fixture(config / "production.conf", "worker.history_bytes=65536\n")
        _ = write_config_fixture(config / "codex_daemon.conf", "# range: 0.001..\ntimeout_seconds=1\n"
                          + "agents_slice=app-agents.slice\n")
        _ = write_config_fixture(config / "script_prompts.conf", "# whole: 1..\nmax_records=4096\n")
        _ = write_config_fixture(config / "accounts.conf", "move.stop_margin_seconds=2\n")
        for name in ("detached_runs.conf", "postmaster.conf", "staff.conf", "user_zone.conf"):
            _ = write_config_fixture(config / name)
        _ = write_registry(config / "models.conf")
        codex_home = Path.home() / ".codex1"
        notes = Path.home() / "rust/hanadocs/agents"
        write_codex_account(codex_home, notes, "codex1")
        _ = cast(object, test.enterContext(patch.dict(os.environ, {
            "XDG_STATE_HOME": str(test.root / "state"), "CONF_DIR": str(config),
            "MODELS_CONFIG_PUBLISH": "0",
            "AGENT_NOTES_DIR": str(notes),
            "HERDR_PROC": str(test.root / "proc"), "HERDR_PLATFORM": "linux",
            "HERDR_PANE_RECORD_DIR": str(test.root / "pane-records"),
            "CLAUDE_CONFIG_DIR": str(test.root / "claude"), "CODEX_HOME": str(codex_home),
            "HERDR_BIN": MISSING_HERDR_BIN, "TMPDIR": str(test.root),
            "UNIT_RUN_DIR": str(test.root / "run"), "ROSTER_RUN_ROOT": str(test.root),
            "SHUTDOWN_STATE_DIR": str(test.root / "shutdown"),
        })))
        create_staff_launch_claude_account("claude2", "worker-fixture@example.invalid")
        _ = test.enterContext(patch.object(pane_reader, "herdr_binary", return_value=MISSING_HERDR_BIN))
        _ = test.enterContext(patch.object(herdr, "Herdr", return_value=self))
        _ = test.enterContext(patch.object(pane_reader, "native_process", side_effect=self.native_process))
        _ = test.enterContext(patch.object(herdr, "_startup_processes", side_effect=self.descendants))
        _ = test.enterContext(patch.object(sessions, "process_start", side_effect=self.process_start))
        def role_account(_role: str) -> accounts.CodexWorkersAccount:
            return accounts.CodexWorkersAccount("codex1", Path(os.environ["CODEX_HOME"]))

        _ = test.enterContext(patch.object(accounts, "role_account", side_effect=role_account))
        _ = test.enterContext(patch.object(accounts, "account_for_unscoped_launch", return_value=accounts.LegacyHomeLaunch()))

    def add(self, row: staff.StaffRow, pane: str, *, live: bool = True,
            family: Literal["claude", "codex"] = "claude", terminal: str = "",
            label: str = "", workspace: str = "w1", tab: str = "w1:t1") -> None:
        fixture_session(row.current_session, staff.ClaudeBackend() if family == "claude" else
                        staff.CodexBackend(Path(os.environ["CODEX_HOME"])))
        self.used_panes.add(pane)
        previous = [identity for identity, value in self.locations.items() if value["tab_id"] == tab]
        self.locations[pane] = {"pane_id": pane, "terminal_id": terminal or "terminal-" + pane,
                                "workspace_id": workspace, "tab_id": tab, "label": label or row.name,
                                "agent_status": "idle", "focused": False}
        if previous:
            self.split_leaf(previous[-1], pane, "right" if len(previous) == 1 else "down", 0.5)
        else:
            self.layouts[tab] = {"type": "pane", "pane_id": pane}
        if live:
            self.activate(row.current_session, pane, family)
        if (row.kind == "worker" and staff.initial_snapshot().by_id(row.id) is not None
                and (live or not label or label == row.name)):
            self.record(row, pane, family)

    def record(self, row: staff.StaffRow, pane: str, family: Literal["claude", "codex"] = "claude") -> None:
        entry: pane_launch.CurrentLaunch = {"staff_id": row.id, "session_id": row.id,
            "pane_id": pane, "kind": family, "cwd": str(Path.cwd()), "name": row.name,
            "model": "", "remote_control": False, "environment": {}, "flags_read": True,
            "written_at": datetime.now(timezone.utc).isoformat()}
        pane_launch.write(pane_launch.record_directory() / f"{self.session}.json", entry)

    def split_leaf(self, pane: str, new_pane: str, direction: str, ratio: float) -> None:
        tab = cast(str, self.locations[pane]["tab_id"])

        def replace(node: dict[str, object]) -> dict[str, object]:
            if node.get("type") == "pane":
                if node["pane_id"] != pane:
                    return node
                return {"type": "split", "direction": direction, "ratio": ratio,
                        "first": node, "second": {"type": "pane", "pane_id": new_pane}}
            return {**node, "first": replace(cast(dict[str, object], node["first"])),
                    "second": replace(cast(dict[str, object], node["second"]))}

        self.layouts[tab] = replace(self.layouts[tab])

    def remove_leaf(self, pane: str) -> None:
        tab = cast(str, self.locations[pane]["tab_id"])

        def remove(node: dict[str, object]) -> dict[str, object]:
            if node.get("type") == "pane":
                return {} if node["pane_id"] == pane else node
            first = remove(cast(dict[str, object], node["first"]))
            second = remove(cast(dict[str, object], node["second"]))
            return {**node, "first": first, "second": second} if first and second else first or second

        self.layouts[tab] = remove(self.layouts[tab])

    @property
    def ratios(self) -> dict[str, float]:
        result: dict[str, float] = {}

        def read(node: dict[str, object]) -> None:
            if node.get("type") != "split":
                return
            first = cast(dict[str, object], node["first"])
            if first.get("type") == "pane":
                result[cast(str, first["pane_id"])] = cast(float, node["ratio"])
            read(first)
            read(cast(dict[str, object], node["second"]))

        for root in self.layouts.values():
            read(root)
        return result

    def activate(self, identity: str, pane: str, family: Literal["claude", "codex"]) -> None:
        pid = FIXTURE_PID_BASE + 600 + len(self.processes)
        native = pane_reader.EnvironmentThread(identity) if family == "claude" else pane_reader.PaneSessionReport(identity)
        environment = {"UNIT_RUN_DIR": run} if (run := os.environ.get("UNIT_RUN_DIR")) else {}
        self.processes[pid] = pane_reader.NativeAgentProcess(native, "fixture-generation", environment)
        self.foreground[pane] = pid, family, [family, "--resume" if family == "claude" else "resume", identity]

    @property
    def process_root(self) -> Path:
        """Use the configured process directory or this fixture's private directory."""
        return Path(os.environ.get("HERDR_PROC", self.process_directory.name))

    def bind_process_root(self, test: unittest.TestCase) -> None:
        """Use the fixture process directory for the test."""
        test.addCleanup(self.process_directory.cleanup)
        _ = cast(object, test.enterContext(patch.dict(os.environ, {"HERDR_PROC": str(self.process_root)})))

    def process_start(self, pid: int) -> str | None:
        """Read the process generation from the private stat file."""
        if pid in self.processes:
            observed = process_start.proc_table_start(pid, self.process_root)
        else:
            observed = process_start.process_start(pid)
        return observed.start if isinstance(observed, process_start.Started) else None

    @contextmanager
    def process_starts(self) -> Generator[None]:
        """Read pane process identities from this fixture's process directory."""
        observed_start = process_start.process_start
        def read(pid: int) -> process_start.ProcessStart:
            if pid in self.processes:
                return process_start.proc_table_start(pid, self.process_root)
            return observed_start(pid)
        with (patch.dict(os.environ, {"HERDR_PROC": str(self.process_root)}),
              patch.object(process_start, "process_start", side_effect=read)):
            yield

    def signal(self, pid: int, number: int) -> None:
        """Stop only an agent that belongs to this fixture."""
        if pid not in self.processes:
            raise AssertionError(f"signal target is outside the fixture: {pid}")
        self.signals.append((pid, number))
        for pane, (agent_pid, _, _) in tuple(self.foreground.items()):
            if pid == agent_pid:
                self.stops.append(self.processes[pid].identity.id)
                self.end_agent(pane)

    def native_process(self, pid: int, kind: str, reported: str = "") -> pane_reader.NativeAgentProcess:
        if self.foreground and kind not in ("claude", "codex"):
            raise AssertionError(f"unexpected family {kind}")
        process = self.processes[pid]
        if isinstance(process.identity, pane_reader.LaunchArgument):
            if not reported:
                raise pane_reader.CodexPaneStarting(pane_reader.StartingCodexPane(pid))
            return pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(reported), process.started, process.environment)
        return process

    def descendants(self, shell: herdr.PaneShell, kind: str,
                    tracked: set[herdr.AgentProcessIdentity]) -> herdr.AgentProcessPresent | herdr.PaneAtShell | herdr.PaneRunning | herdr.PaneProcessesUnreadable:
        del tracked
        pane = next((pane for pane, pid in self.shells.items() if pid == shell.pid), "")
        if pane not in self.locations or pane in self.unknown:
            return herdr.PaneProcessesUnreadable()
        process = self.foreground.get(pane)
        if process is None:
            return herdr.PaneAtShell()
        if process[1] == kind and process[0] in self.processes:
            return herdr.AgentProcessPresent((herdr.AgentProcessIdentity(process[0], 1),))
        return herdr.PaneRunning((process[1],))

    @override
    def startup_processes(self, pane: str, kind: str, timeout: float) -> herdr.PaneStartupObservation:
        del kind, timeout
        if pane not in self.locations:
            raise herdr_types.HerdrFailure("fixture pane is absent", "pane_not_found")
        process = self.foreground.get(pane)
        activity = (herdr.AgentProcessPresent((herdr.AgentProcessIdentity(process[0], 1),))
                    if process is not None else herdr.PaneAtShell())
        return herdr.PaneStartupObservation(herdr.PaneShell(991000), activity)

    @override
    def pane_agent_process(self, pane: str, terminal: str) -> herdr.AgentProcessIdentity:
        with patch.dict(os.environ, {"HERDR_PROC": str(self.process_root)}):
            return super().pane_agent_process(pane, terminal)

    @override
    def native_pane_process(self, pane: str, kind: str, timeout: float, *,
                            pane_row: Mapping[str, object] | pane_reader.PaneNotRead = pane_reader.PANE_NOT_READ) -> pane_reader.NativeAgentProcess:
        del timeout, pane_row
        if pane in self.foreground and self.foreground[pane][0] in self.unreadable_environment:
            raise herdr_types.HerdrFailure("process environment is unreadable")
        if self.report_reads_before_publish and any(
                command[:3] == ("agent", "prompt", pane) for command in self.commands):
            self.locations[pane]["agent_status"] = self.turn_end_status.value
            self.report_reads_before_publish -= 1
            if self.report_reads_before_publish == 0:
                process = self.processes[self.foreground[pane][0]]
                self.locations[pane]["agent_session"] = {"value": process.identity.id}
                self.processes[self.foreground[pane][0]] = pane_reader.NativeAgentProcess(
                    pane_reader.PaneSessionReport(process.identity.id), process.started, process.environment)
        info = pane_reader.json_object(self.result("pane", "process-info", "--pane", pane).get("process_info"), "fixture processes")
        return herdr.pane_native_process(info, kind, self.locations[pane])

    def launch_through_herdr(self, name: str, destination: herdr.NewTab | herdr.SplitPane | herdr.ExistingPane,
                            prepared: herdr.PreparedAgentEnvironment, kind: str, agent_arguments: list[str],
                            opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt, timeout_ms: int, *, agent: str,
                            reported_unknown: str = "",
                            agent_name: str | herdr.AgentNameSource = herdr.AgentNameSource.MEMBER_REFERENCE,
                            configured: LaunchConfiguration = member_launch.LAUNCH_WITHOUT_STAFF) -> herdr.AgentLaunched:
        """Use the real command builder with the private pane transport."""
        server_result = self.result

        def result(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
            if arguments[:2] == ("pane", "split"):
                number = 1 + max((int(pane.split(":p")[-1]) for pane in self.used_panes
                                  if pane.split(":p")[-1].isdigit()), default=0)
                return {"pane": {"pane_id": "w1:p" + str(number)}}
            return server_result(*arguments, deadline=deadline)

        def start(session: str, pane: str, family: str, arguments: list[str],
                  prompt: herdr.OpeningPrompt | herdr.NoOpeningPrompt, timeout: int, *,
                  agent: str,
                  claude_pane: herdr.ClaudePaneLaunch | herdr.ClaudePaneData = herdr.ClaudePaneData.LOOK_UP_MEMBER,
                  ) -> herdr.PromptSubmitOutcome | herdr.PromptSubmissionNotRequired:
            del claude_pane
            launched = self.launch(session, destination, prepared, family, arguments, prompt, timeout,
                                   agent=agent, agent_name=agent_name, configured=configured)
            if launched.pane != pane:
                raise AssertionError(f"fixture started {launched.pane}; expected {pane}")
            return launched.outcome

        with (patch.object(self, "result", side_effect=result), patch.object(self, "run_in_pane"),
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(herdr, "start_agent", side_effect=start)):
            return LAUNCH_PREPARED_AGENT(name, destination, prepared, kind, agent_arguments, opening, timeout_ms,
                agent=agent, reported_unknown=reported_unknown, agent_name=agent_name, configured=configured)

    def fresh_identity(self, server_name: str, configured: LaunchConfiguration) -> str:
        """Give a launch without a session a native ID. A staff launch gets an ID that no staff row has."""
        if isinstance(configured, member_launch.LaunchWithoutStaff):
            return fixture_runtime_id(f"backend-{server_name}")
        while True:
            number = self.fresh_launches.setdefault(server_name, 1)
            identity = fixture_runtime_id(f"backend-{server_name}" + (f"#{number}" if number > 1 else ""))
            if staff.snapshot().by_current_session(identity) is None:
                return identity
            self.fresh_launches[server_name] = number + 1

    def launch(self, name: str, destination: herdr.NewTab | herdr.SplitPane | herdr.ExistingPane,
               prepared: herdr.PreparedAgentEnvironment, kind: str, agent_arguments: list[str],
               opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt, timeout_ms: int, *, agent: str,
               reported_unknown: str = "",
               agent_name: str | herdr.AgentNameSource = herdr.AgentNameSource.MEMBER_REFERENCE,
               configured: LaunchConfiguration = member_launch.LAUNCH_WITHOUT_STAFF) -> herdr.AgentLaunched:
        del name, opening, reported_unknown
        if isinstance(destination, herdr.NewTab):
            raise AssertionError("a worker must not create a tab")
        server_name = agent_name if isinstance(agent_name, str) else agent
        self.agent_names.append(server_name)
        self.launches.append(destination)
        self.launch_directories.append(prepared.directory)
        self.launch_timeouts.append(timeout_ms)
        self.requests.append((kind, agent_arguments.copy(), prepared.env.copy()))
        if isinstance(destination, herdr.SplitPane):
            pane = "w1:p" + str(1 + max((int(identity.split(":p")[-1]) for identity in self.used_panes
                                         if identity.split(":p")[-1].isdigit()), default=0))
            anchor = self.locations[destination.of_pane]
            self.locations[pane] = {**anchor, "pane_id": pane, "label": destination.label,
                                    "terminal_id": "terminal-" + pane, "focused": False, "agent_status": "idle"}
            _ = self.locations[pane].pop("agent_session", None)
            self.split_leaf(destination.of_pane, pane, destination.direction, destination.ratio)
        else:
            pane = destination.pane
            if pane in self.foreground:
                raise AssertionError("cannot launch in a busy pane")
        self.used_panes.add(pane)
        if self.interrupt == "split":
            self.interrupt = ""
            raise OSError("interrupted after split")
        identity = next((agent_arguments[index + 1] for index, argument in enumerate(agent_arguments[:-1])
                         if argument in ("--resume", "resume", "--session-id")), "") or self.fresh_identity(server_name, configured)
        self.activate(identity, pane, cast(Literal["claude", "codex"], kind))
        pid, family, _ = self.foreground[pane]
        identity = self.processes[pid].identity.id
        self.processes[pid].environment.update(prepared.env)
        self.locations[pane]["cwd"] = str(prepared.directory)
        process_root = self.process_root / str(pid)
        process_root.mkdir(parents=True, exist_ok=True)
        write_text_atomic(process_root / "stat", f"{pid} (fixture) S " + "0 " * 18 + "1\n")
        write_text_atomic(process_root / "environ",
                          "\0".join(f"{key}={value}" for key, value in self.processes[pid].environment.items()) + "\0")
        foreground_test_support.write_argv(self.process_root, pid, [kind, *agent_arguments])
        self.foreground[pane] = pid, family, [kind, *agent_arguments]
        if kind == "codex" and "resume" not in agent_arguments:
            process = self.processes[pid]
            self.processes[pid] = pane_reader.NativeAgentProcess(pane_reader.LaunchArgument(process.identity.id), process.started, process.environment)
        fixture_session(identity, staff.ClaudeBackend() if kind == "claude" else
                        staff.CodexBackend(Path(prepared.env["CODEX_HOME"])))
        if kind == "codex":
            source = Path(prepared.env["CODEX_HOME"]) / "sessions" / f"{identity}.jsonl"
            if not source.read_text():
                write_text_atomic(source, json.dumps({"type": "session_meta", "payload": {"id": identity}}) + "\n")
        if kind == "claude" and self.publish_claude_start or kind == "codex" and not isinstance(
                self.processes[pid].identity, pane_reader.LaunchArgument):
            entry = pane_launch.launch(pane, identity, str(prepared.directory), prepared.env,
                                       [kind, *agent_arguments], kind=cast(Literal["claude", "codex"], family))
            if kind == "codex":
                entry["name"] = server_name
            pane_launch.write(pane_launch.record_directory() / f"{self.session}.json", entry)
        if self.interrupt == "agent":
            self.interrupt = ""
            raise OSError("interrupted after agent start")
        if self.disappear_after_launch:
            del self.locations[pane]
        return herdr.AgentLaunched(pane, self.outcome)

    def remove_pane(self, pane: str) -> None:
        self.closed.append((pane, str(self.locations[pane]["terminal_id"])))
        self.remove_leaf(pane)
        del self.locations[pane]
        _ = self.foreground.pop(pane, None)
        self.exiting_panes.discard(pane)

    def end_agent(self, pane: str) -> None:
        del self.foreground[pane]
        if pane in self.exiting_panes:
            self.remove_pane(pane)
        else:
            self.locations[pane]["agent_status"] = "done"

    def stop(self, row: staff.StaffRow, client: herdr.Herdr, *, deadline: float = math.inf) -> bool:
        if client is not self:
            raise AssertionError("stop uses another client")
        self.stop_deadlines.append(deadline)
        self.stops.append(str(row.current_session))
        for pane, (pid, _, _) in tuple(self.foreground.items()):
            if self.processes[pid].current_identity == row.current_session:
                self.end_agent(pane)
        return True

    @override
    def socket_request(self, method: str, **params: object) -> dict[str, object]:
        if method == "layout.set_split_ratio":
            pane = cast(str, params["pane_id"])
            ratio = cast(float, params["ratio"])
            path = cast(list[bool], params["path"])
            node = self.layouts[cast(str, self.locations[pane]["tab_id"])]
            for second in path:
                if node.get("type") != "split":
                    raise AssertionError(f"ratio path has no split: {path}")
                node = cast(dict[str, object], node["second" if second else "first"])
            if node.get("type") != "split":
                raise AssertionError(f"ratio path has no split: {path}")
            node["ratio"] = ratio
            self.layout_changes.append((pane, ratio))
            return {}
        if method != "layout.export":
            raise AssertionError(f"unexpected socket request {method}: {params}")
        return {"layout": {"root": deepcopy(self.layouts[cast(str, params["tab_id"])])}}

    @override
    def result(self, *arguments: str, deadline: float = math.inf) -> dict[str, object]:
        self.reads.append(arguments)
        del deadline
        if arguments[:2] == ("pane", "list"):
            if self.unreadable:
                raise herdr_types.HerdrFailure("pane inventory unreadable")
            return {"panes": [dict(value) for value in self.locations.values()]}
        if arguments[:2] == ("pane", "process-info"):
            pane = arguments[-1]
            self.process_reads.append(pane)
            if pane in self.unknown:
                raise herdr_types.HerdrFailure(self.unknown[pane])
            shell = self.shells.setdefault(pane, FIXTURE_PID_BASE + len(self.shells))
            pid, name, argv = self.foreground.get(pane, (shell, "zsh", ["zsh"]))
            foreground_test_support.write_argv(self.process_root, pid, argv, parent=shell if pid != shell else 1)
            return {"process_info": {"shell_pid": shell, "foreground_process_group_id": pid,
                                      "foreground_processes": [{"pid": pid, "name": name, "argv": argv,
                                                                "cwd": (self.locations[pane].get("cwd", str(Path.cwd()))
                                                                        if pane in self.locations else str(Path.cwd()))}]}}
        if arguments[:2] == ("agent", "get"):
            return {"agent": {"agent_status": self.locations[arguments[2]]["agent_status"]}}
        if arguments[:2] == ("agent", "list"):
            return {"agents": [{"pane_id": pane, "agent": "worker", "agent_status": self.locations[pane]["agent_status"]}
                                for pane in self.foreground]}
        if arguments[:2] == ("workspace", "list"):
            return {"workspaces": [{"workspace_id": "w1", "label": "unit", "focused": True},
                                   {"workspace_id": "w2", "label": "other", "focused": False}]}
        if arguments[:2] == ("tab", "list"):
            return {"tabs": [{"tab_id": "w1:t1", "workspace_id": "w1", "label": "unit"},
                             {"tab_id": "w2:t2", "workspace_id": "w2", "label": "other"}]}
        raise AssertionError(f"unexpected server read {arguments}")

    @override
    def run(self, *arguments: str, deadline: float = math.inf) -> str:
        del deadline
        self.commands.append(arguments)
        if arguments[:2] == ("pane", "close"):
            self.remove_pane(arguments[2])
        elif arguments[:2] == ("pane", "read"):
            pane = arguments[2]
            if pane in self.screens:
                return self.screens[pane]
            return CODEX_EMPTY_INPUT_SCREEN if pane in self.foreground and self.foreground[pane][1] == "codex" else ""
        elif arguments[:2] == ("agent", "prompt") and arguments[2] in self.foreground:
            pane = arguments[2]
            if arguments[3] == "/quit":
                self.end_agent(pane)
                return ""
            pid = self.foreground[pane][0]
            process = self.processes[pid]
            if not self.report_reads_before_publish:
                self.locations[pane]["agent_session"] = {"value": process.identity.id}
                self.processes[pid] = pane_reader.NativeAgentProcess(
                    pane_reader.PaneSessionReport(process.identity.id), process.started, process.environment)
        return ""

    @override
    def wait_turn_end(self, pane: str, timeout_ms: int) -> herdr.ObservedAgentState | herdr.WaitTimedOut:
        def wait(arguments: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            del timeout
            command = tuple(arguments[3:])
            self.commands.append(command)
            self.report_reads_at_wait.append(self.report_reads_before_publish)
            states = {command[index + 1] for index, argument in enumerate(command[:-1]) if argument == "--until"}
            if self.first_turn_timeout or (self.turn_end_status.value not in states
                                           and self.turn_end_status != herdr.AgentStatus.BLOCKED):
                return subprocess.CompletedProcess(arguments, 1,
                    json.dumps({"error": {"code": "timeout", "message": "deadline"}}), "")
            self.locations[pane]["agent_status"] = self.turn_end_status.value
            return subprocess.CompletedProcess(arguments, 0,
                json.dumps({"result": {"agent": {"agent_status": self.turn_end_status.value}}}), "")

        with patch.object(pane_reader, "run_program", side_effect=wait):
            return super().wait_turn_end(pane, timeout_ms)


class WorkerPaneTests(StaffTestCase):
    world: PaneWorld = PaneWorld()
    parent_id: staff.StaffId = staff.StaffId("")

    def test_fake_pane_server_does_not_need_herdr_on_path(self) -> None:
        with patch.dict(os.environ, {"HERDR_BIN": ""}), patch.object(shutil, "which", return_value=None):
            world = PaneWorld()
        self.assertEqual(world.binary, MISSING_HERDR_BIN)

    def test_ordinary_worker_start_refuses_a_live_document_job(self) -> None:
        job_id = "a" * 64
        _ = staff.reserve_document_job_host(self.parent, job_id, "b" * 64, "natedev")
        name = staff.WorkerName.parse("document-review")
        native = staff.native_id(fixture_runtime_id(name.value))
        _ = staff.publish_document_job(self.parent, native, name.value, staff.SessionHome(self.root),
            staff.NativeOwnerStart("codex", "natedev", datetime.now(timezone.utc)), job_id, "reviewer")
        with patch.object(herdr, "launch_prepared_agent", side_effect=AssertionError("ordinary client started")):
            result = worker_panes.start_or_resume(self.parent.id, name, "review")
        self.assertEqual(result, worker_panes.AdmissionRefused("A document job cannot resume as an ordinary worker.\n" +
            "Run `/astra_review --retry <run folder>` or repeat the original `assign.sh` request with the same request ID."))

    @property
    def parent(self) -> staff.StaffRow:
        row = staff.by_id(self.parent_id)
        assert row is not None
        return row

    @override
    def setUp(self) -> None:
        super().setUp()
        showrunner = fixture_member("showrunner", name="showrunner")
        self.parent_id = fixture_member("unit", name="unit", parent=showrunner.id,
                                        worktree=staff.PresentWorktree("natedev", self.root)).id
        self.world = PaneWorld()
        self.world.setup(self)
        self.write_test_route(self.root / "home")
        _ = self.enterContext(patch.object(staff, "local_snapshot", side_effect=staff.snapshot))
        self.world.add(self.parent, "w1:p0")
        _ = self.enterContext(patch.object(unit_runs, "RUN_ROOT", self.root / "unit-runs"))
        _ = self.enterContext(patch.object(unit_runs, "FORMER_RUN_ROOT", self.root / "former-runs"))
        _ = self.enterContext(patch.object(herdr, "launch_prepared_agent", side_effect=self.world.launch))
        _ = self.enterContext(patch.object(restart, "stop_row", side_effect=self.world.stop))

    @staticmethod
    def write_test_route(home: Path, *, codex: str = "codex1") -> None:
        groups = fixture_groups_file(home)
        selections = cast(dict[str, object], json.loads(groups.read_text()))
        selections["test"] = {"claude": "claude2", "codex": codex}
        _ = groups.write_text(json.dumps(selections))

    @override
    @contextmanager
    def machine(self, machine: FixtureMachine) -> Generator[None]:
        with super().machine(machine):
            if machine == "mac":
                self.write_test_route(self.root / "mac")
            yield

    def use_test_parent(self) -> None:
        self.forget_rows(self.parent_id)
        runner = fixture_member("test_showrunner", name="i1716-fixture-12-showrunner")
        self.parent_id = fixture_member("test_unit", name="i1716-fixture-12-director", parent=runner.id,
                                        worktree=staff.PresentWorktree("natedev", self.root)).id
        self.world.add(self.parent, "w1:p0")

    def worker(self, name: str = "impl2", *, family: Literal["claude", "codex"] = "claude") -> staff.StaffRow:
        backend = staff.ClaudeBackend() if family == "claude" else staff.CodexBackend(Path(os.environ["CODEX_HOME"]))
        row = fixture_worker(name, self.parent.id, backend=backend)
        current = staff.native_id(fixture_runtime_id("current-" + name))
        result = staff.update_current_session(row.current_session, current)
        fixture_session(current, backend)
        final_reply(result)
        return result

    def test_worker_launch_arguments_use_role_service_tiers(self) -> None:
        registry = self.root / "conf/models.conf"
        source = ('[roles]\nworker.implement=codex:gpt-fixture:high\nworker.test=codex:gpt-fixture:high\n'
                  + 'worker.review=claude:opus:high\nworker.fix=codex:gpt-fixture:\n'
                  + '[service_tiers]\nworker=flex\nworker.implement=fast\n')
        catalog = '[codex.agents]\ngpt-fixture=high\n[claude.agents]\nopus=high\n'
        _ = registry.write_text(source + catalog)
        launch = worker_panes.launch_arguments
        tiers: tuple[tuple[staff.WorkerRole, str], ...] = (("impl", "fast"), ("test", "flex"))
        for role, tier in tiers:
            self.assertIn(f'service_tier="{tier}"', launch(worker_panes.launch_policy(role), "", self.root))
        claude = launch(worker_panes.launch_policy("review"), "", self.root)
        self.assertTrue(all("service_tier" not in argument for argument in claude))
        _ = registry.write_text(source.replace("worker=flex\n", "") + catalog)
        native = launch(worker_panes.launch_policy("fix"), "", self.root)
        self.assertTrue(all("service_tier" not in argument for argument in native))
        self.assertTrue(all("model_reasoning_effort" not in argument for argument in native))

    def test_worker_account_pin_uses_the_saved_kind(self) -> None:
        identity = staff.StaffId("worker-profile")
        settings = models_registry.LaunchSettings("codex", "gpt-test", "high", "")
        cases: tuple[tuple[staff.Kind, str, bool], ...] = (
            ("worker", "i1716-live-worker", False), ("test_worker", "test-worker", True))
        for kind, name, test in cases:
            worker = staff.StaffRow(identity, kind, name, staff.ReportsTo(self.parent.id), current_session=identity)
            pin = note_file.NumberedAccountLabel("codex", 9 if test else 2)
            with (self.subTest(name=name), patch.object(moves, "member_pin", return_value=pin) as read,
                  patch.object(moves, "test_member_account") as unbound):
                launch = worker_panes._configured_worker_profile(worker, settings)  # pyright: ignore[reportPrivateUsage]
                self.assertEqual(launch.account, pin)
                read.assert_called_once_with(identity, "workers", test_member=test)
                unbound.assert_not_called()

    def test_worker_admission_checks_the_resolved_profile_in_the_launch_receipt(self) -> None:
        self.use_test_parent()
        row = self.worker("i1716-00e4a339-6-receipt", family="codex")
        row = staff.set_worker_role(row.id, staff.KnownWorkerRole("impl"))
        registry = self.root / "conf/models.conf"
        _ = write_registry(registry, {"roles": {"worker.implement": "codex:unavailable-default:high",
                       f"worker.{row.id}": "codex:gpt-test:high"},
             "service_tiers": {f"worker.{row.id}": "flex"}}, update=True)
        name = staff.WorkerName.parse(row.name)
        binding = worker_panes.bind_worker_launch(staff.snapshot(), self.parent, name, "impl")
        self.assertIsInstance(binding, worker_panes.WorkerLaunchBinding)
        assert isinstance(binding, worker_panes.WorkerLaunchBinding)
        expected = models_registry.LaunchSettings("codex", "gpt-test", "high", "flex")
        self.assertEqual(binding.policy.settings, expected)
        mutations = (expected._replace(model="gpt-kept-sol"), expected._replace(effort="medium"),
                     expected._replace(service_tier="fast"))
        launches = len(self.world.launches)
        for settings in mutations:
            with self.subTest(settings=settings):
                stale = replace(binding, policy=replace(binding.policy, settings=settings))
                with patch.dict(os.environ, stale.environment(os.environ), clear=True):
                    result = self.start(row.name)
                self.assertIsInstance(result, worker_panes.StartRefused)
                assert isinstance(result, worker_panes.StartRefused)
                self.assertIn("the selected worker launch changed before admission", result.detail)
                self.assertEqual(len(self.world.launches), launches)
        with patch.dict(os.environ, binding.environment(os.environ), clear=True):
            started = self.start(row.name)
        self.assertIsInstance(started, worker_panes.OpenWorker)
        self.assertEqual(len(self.world.launches), launches + 1)
        self.assertIn('service_tier="flex"', self.world.requests[-1][1])

    def test_new_test_worker_binds_only_the_test_account(self) -> None:
        self.use_test_parent()
        _ = write_registry(self.root / "conf/models.conf", {"roles": {"worker.implement": "codex:gpt-test:high"}}, update=True)
        configuration = models_registry.launch_snapshot()
        name = staff.WorkerName.parse("fixture-new-worker")
        groups = checked_groups_file(self.root / "groups.json")
        with (patch.object(role_map, "groups_file", return_value=groups),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(role_map, "read_role_map", side_effect=AssertionError("read the live route"))):
            refused = self.start(name.value)
            assert isinstance(refused, worker_panes.StartRefused), refused
            self.assertIn("missing codex test account", refused.detail)
            self.assertEqual(self.world.launches, [])
            _ = groups.write_text('{"workers":"codex2","test":{"codex":"codex1"}}')
            binding = worker_panes.bind_worker_launch(staff.snapshot(), self.parent, name, "impl", configuration=configuration)
            assert isinstance(binding, worker_panes.WorkerLaunchBinding), binding
            self.assertEqual(binding.configured.account.label, "codex1")
            result = worker_panes.start_or_resume(self.parent.id, name, "impl")
        assert isinstance(result, worker_panes.OpenWorker), result
        self.assertEqual(result.row.kind, "test_worker")
        self.assertEqual(len(self.world.requests), 1)
        self.assertEqual(self.world.requests[0][2]["CODEX_HOME"], str(Path.home() / ".codex1"))

    def observation(self, row: staff.StaffRow) -> worker_panes.WorkerPane:
        return next(item for item in worker_panes.observe(self.parent.id, staff.snapshot()) if item.row.id == row.id)

    def test_observe_parents_shares_one_read_and_keeps_each_parents_worker_states(self) -> None:
        active, stopped, absent = self.worker("active"), self.worker("stopped"), self.worker("absent")
        self.world.add(active, "w1:p1")
        self.world.add(stopped, "w1:p2", live=False)
        runner = fixture_member("showrunner", name="second-show")
        parent = fixture_member("unit", name="second-unit", parent=runner.id,
                                worktree=staff.PresentWorktree("natedev", self.root / "second"))
        other = fixture_worker(active.name, parent.id)
        self.world.add(parent, "w2:p0", workspace="w2", tab="w2:t2")
        self.world.add(other, "w2:p1", workspace="w2", tab="w2:t2")
        parent_process = self.world.foreground["w1:p0"]
        for publication in ("current", "misleading", "legacy"):
            with self.subTest(publication=publication):
                if publication != "current":
                    self.world.record(self.parent, "w1:p0")
                    path = pane_launch.record_directory() / "agents.json"
                    entries = pane_launch.read(path)
                    for row, pane in ((self.parent, "w1:p0"), (stopped, "w1:p2")):
                        cast(pane_launch.StaffPaneLaunch, entries[pane])["staff_id"] = row.id
                        self.world.locations[pane]["label"] = other.name
                    if publication == "legacy":
                        for row, pane in ((self.parent, "w1:p0"), (stopped, "w1:p2")):
                            entries[pane] = pane_launch.NativePaneLaunch(pane_id=pane, session_id=row.current_session,
                                cwd=str(self.root), name=row.name, kind="claude", model="", remote_control=False,
                                environment={}, flags_read=True, written_at=entries[pane]["written_at"])
                    write_text_atomic(path, json.dumps(entries))
                    _ = self.world.foreground.pop("w1:p0", None)
                record = staff.snapshot()
                with (patch.object(self.world, "panes", wraps=self.world.panes) as panes,
                      patch.object(self.world, "scan_row_panes", wraps=self.world.scan_row_panes) as scan,
                      patch.object(self.world, "agents", wraps=self.world.agents) as agents):
                    found = worker_panes.observe_parents([self.parent, parent], record)
                self.assertEqual((panes.call_count, scan.call_count, agents.call_count), (1, 1, 1))
                self.assertEqual({item.row.id: item for item in found[self.parent.id]}, {
                    active.id: worker_panes.OpenWorker(active, "w1:p1", "terminal-w1:p1", herdr.AgentStatus.IDLE),
                    stopped.id: worker_panes.StoppedWorker(stopped, "w1:p2", "terminal-w1:p2"),
                    absent.id: worker_panes.ClosedWorker(absent)})
                self.assertEqual(found[parent.id], [worker_panes.OpenWorker(other, "w2:p1", "terminal-w2:p1", herdr.AgentStatus.IDLE)])
        self.world.foreground["w1:p0"] = parent_process
        self.world.unknown["w2:p1"] = "process permission denied"
        found = worker_panes.observe_parents([self.parent, parent], record)
        self.assertEqual(found[parent.id], [worker_panes.ProcessUnknownWorker(
            other, "w2:p1", "terminal-w2:p1", "process permission denied")])
        self.assertIsInstance(next(item for item in found[self.parent.id] if item.row.id == absent.id),
                              worker_panes.ClosedWorker)
        self.world.unreadable = True
        found = worker_panes.observe_parents([self.parent, parent], record)
        self.assertTrue(all(isinstance(item, worker_panes.UncertainWorker) for states in found.values() for item in states))
        self.assertEqual(self.world.commands, [])

    def test_observe_no_parents_makes_no_herdr_call(self) -> None:
        with patch.object(herdr, "Herdr", side_effect=AssertionError("no parents need panes")):
            self.assertEqual(worker_panes.observe_parents([], staff.snapshot()), {})

    def start(self, name: str = "impl2", role: staff.WorkerRole | worker_panes.WorkerRoleUnavailable = "impl",
              *, account: worker_panes.ConfiguredWorkerAccount | worker_panes.DestinationWorkerAccount | accounts.AccountSelection = worker_panes.ConfiguredWorkerAccount.CURRENT) -> worker_panes.WorkerStart:
        result = worker_panes.start_or_resume(self.parent.id, staff.WorkerName.parse(name), role, account=account)
        if isinstance(result, worker_panes.OpenWorker):
            idle_transcript(result.row)
        return result

    def test_new_worker_admission_completes_the_started_pane_home(self) -> None:
        self.world.session = "TEST-admission"
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"HERDR_PANE_RECORD_DIR": str(pane_record.record_directory())})))
        for retained_launch in (True, False):
            with self.subTest(retained_launch=retained_launch):
                homes: list[str] = []

                def started(session: str, destination: herdr.NewTab | herdr.SplitPane | herdr.ExistingPane,
                            prepared: herdr.PreparedAgentEnvironment, kind: str, arguments: list[str],
                            opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt, timeout_ms: int, *, agent: str,
                            reported_unknown: str = "",
                            agent_name: str | herdr.AgentNameSource = herdr.AgentNameSource.MEMBER_REFERENCE,
                            configured: LaunchConfiguration = member_launch.LAUNCH_WITHOUT_STAFF) -> herdr.AgentLaunched:
                    result = self.world.launch(session, destination, prepared, kind, arguments, opening, timeout_ms,
                                               agent=agent, reported_unknown=reported_unknown, agent_name=agent_name,
                                               configured=configured)
                    process = self.world.processes[self.world.foreground[result.pane][0]]
                    identity = process.identity.id
                    self.assertIsNone(staff.snapshot().by_current_session(identity))
                    entry = pane_launch.launch(result.pane, identity, str(prepared.directory), prepared.env,
                                               [kind, *arguments], kind=cast(Literal["claude", "codex"], kind))
                    homes.append(str(cast(staff.SessionHome, pane_launch.config_home(entry, record=staff.StaffSnapshot(()))).path))
                    if retained_launch:
                        pane_record.write("TEST-admission", entry)
                        self.assertIn("config_dir", entry)
                    else:
                        for path in pane_launch.record_directory().glob("*.json"):
                            path.unlink()
                    return result

                with patch.object(herdr, "launch_prepared_agent", side_effect=started):
                    result = self.start(f"TEST-admission-{retained_launch}")
                self.assertIsInstance(result, worker_panes.OpenWorker)
                assert isinstance(result, worker_panes.OpenWorker)
                self.assertEqual(result.row.home, staff.SessionHome(Path(homes[0])))
                self.assertEqual(staff.by_id(result.row.id), result.row)
                self.assertEqual(staff.backend(result.row), staff.CodexBackend(Path(homes[0])))
                if retained_launch:
                    saved = pane_record.read_strict("TEST-admission")[result.pane]
                    self.assertNotIn("config_dir", saved)
                    self.assertEqual(saved.get("staff_id"), result.row.id)

    def test_recovered_worker_admission_completes_the_started_pane_home(self) -> None:
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"HERDR_PANE_RECORD_DIR": str(pane_record.record_directory())})))
        identity = staff.native_id(fixture_runtime_id("TEST-recovered-worker"))
        row = staff.StaffRow(identity, "worker", "TEST-recovered", staff.ReportsTo(self.parent.id), current_session=identity)
        home = self.root / "codex"
        fixture_session(identity, staff.CodexBackend(home))
        self.world.add(row, "w1:p1", family="codex", label=worker_panes.agent_name(self.parent, row.name))
        self.world.processes[self.world.foreground["w1:p1"][0]].environment["CODEX_HOME"] = str(home)
        self.world.locations["w1:p1"]["cwd"] = str(self.root)
        entry = pane_launch.launch("w1:p1", identity, str(self.root), {"CODEX_HOME": str(home)}, ["codex"], kind="codex")
        entry["name"] = row.name
        pane_record.write("agents", entry)
        pane_record.write("TEST-recovery", entry)
        self.assertIsNone(staff.snapshot().by_current_session(identity))
        with patch.object(self.world, "session", "TEST-recovery"):
            result = self.start(row.name)
        self.assertIsInstance(result, worker_panes.OpenWorker)
        assert isinstance(result, worker_panes.OpenWorker)
        self.assertEqual(result.row.home, staff.SessionHome(home))
        self.assertEqual(staff.by_id(result.row.id), result.row)
        saved = pane_record.read_strict("TEST-recovery")["w1:p1"]
        self.assertNotIn("config_dir", saved)
        self.assertEqual(self.world.launches, [])

        for explicit_home in (True, False):
            with self.subTest(retained_launch=False, explicit_home=explicit_home):
                identity = staff.native_id(fixture_runtime_id(f"unrecorded-recovery-{explicit_home}"))
                row = staff.StaffRow(identity, "worker", f"unrecorded-{explicit_home}",
                                     staff.ReportsTo(self.parent.id), current_session=identity)
                home = self.root / "process-account" if explicit_home else Path.home() / ".codex"
                fixture_session(identity, staff.CodexBackend(home))
                pane = "w1:p2" if explicit_home else "w1:p3"
                self.world.add(row, pane, family="codex", label=worker_panes.agent_name(self.parent, row.name))
                process = self.world.processes[self.world.foreground[pane][0]]
                # This process models an interrupted worker start before its thread is proved.
                self.world.processes[self.world.foreground[pane][0]] = pane_reader.NativeAgentProcess(
                    pane_reader.LaunchArgument(process.identity.id), process.started, process.environment)
                if explicit_home:
                    process.environment["CODEX_HOME"] = str(home)
                self.world.locations[pane]["cwd"] = str(self.root)
                (pane_launch.record_directory() / f"fixture-{identity}.json").unlink()
                publications: list[worker_admission.PublishedWorker] = []
                publish_worker = worker_admission.publish

                def publish(allowed: worker_admission.WorkerStartAllowed, runtime_id: str, *,
                            launch_home: staff.SessionHome | staff.HomeUnknown = worker_admission.UNKNOWN_LAUNCH_HOME
                            ) -> worker_admission.PublishedWorker:
                    published = publish_worker(allowed, runtime_id, launch_home=launch_home)
                    publications.append(published)
                    return published

                with patch.object(worker_admission, "publish", side_effect=publish):
                    result = self.start(row.name, account=accounts.CodexWorkersAccount(
                        "codex3", self.root / "selected-account"))
                self.assertIsInstance(result, worker_panes.OpenWorker)
                assert isinstance(result, worker_panes.OpenWorker)
                self.assertEqual([item.row.home for item in publications], [staff.SessionHome(home)])
                self.assertEqual(result.row.home, staff.SessionHome(home))
                self.assertEqual(staff.by_id(result.row.id), result.row)
                self.assertEqual(staff.backend(result.row), staff.CodexBackend(home))
                self.assertEqual(self.world.launches, [])
                publication = pane_launch.read(pane_launch.record_directory() / "agents.json")[pane]
                self.assertEqual(publication.get("staff_id"), result.row.id)

    def test_a_worker_name_with_its_owner_prefix_keeps_one_prefix_on_the_pane(self) -> None:
        name = self.parent.name + "-astra-reviewer"
        opened = self.start(name, "astra-reviewer")
        self.assertIsInstance(opened, worker_panes.OpenWorker)
        assert isinstance(opened, worker_panes.OpenWorker)
        self.assertEqual(self.world.agent_names, [name])
        self.assertEqual(self.world.locations[opened.pane]["label"], name)
        self.assertEqual(opened.row.name, name)

    def test_each_parent_uses_its_name_for_the_server_agent_and_keeps_the_worker_name(self) -> None:
        first = self.start("impl")
        self.assertIsInstance(first, worker_panes.OpenWorker)
        second_root = self.root / "second-unit"
        second_root.mkdir()
        parent = fixture_member("unit", name="second-unit", parent=self.parent.parent,
                                worktree=staff.PresentWorktree("natedev", second_root))
        self.world.add(parent, "w2:p0", workspace="w2", tab="w2:t2")
        second = worker_panes.start_or_resume(parent.id, staff.WorkerName.parse("impl"), "impl")
        self.assertIsInstance(second, worker_panes.OpenWorker)
        assert isinstance(first, worker_panes.OpenWorker)
        assert isinstance(second, worker_panes.OpenWorker)
        self.assertEqual(self.world.agent_names, ["unit-impl", "second-unit-impl"])
        self.assertEqual([first.row.name, second.row.name], ["impl", "impl"])
        self.assertEqual([self.world.locations[result.pane]["label"] for result in (first, second)], ["unit-impl", "second-unit-impl"])
        self.assertEqual([first.row.parent, second.row.parent],
                         [staff.ReportsTo(self.parent.id), staff.ReportsTo(parent.id)])

    def command(self, *arguments: str) -> tuple[int, str, str]:
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            code = worker_panes.main(list(arguments))
        return code, output.getvalue(), errors.getvalue()

    def test_cli_hold_preflight_preserves_the_legacy_unreadable_policy_refusal(self) -> None:
        test_holds.write_holds_config(self.root / "conf")
        until = datetime.now(timezone.utc) + timedelta(hours=1)
        hold = test_holds.add_fixture_hold("codex", self.root / "source.jsonl", until)
        self.assertEqual(hold.returncode, 0, hold.stdout + hold.stderr)
        for error in (OSError("cannot read models.conf"), ValueError("invalid model settings"),
                      subprocess.SubprocessError("model settings command failed")):
            with (self.subTest(error=error), patch.dict(os.environ, {"CODEX_THREAD_ID": self.parent.current_session}),
                  patch.object(models_registry, "launch_snapshot", side_effect=error)):
                self.assertEqual(self.command("start-or-resume", "i1716-00e4a339-6-held-pane", "--role", "impl"),
                                 (worker_panes.ExitCode.REFUSED, "", f"invalid role configuration: impl: {error}\n"))
        self.assertEqual(self.world.launches, [])

    def test_caller_policy_without_configuration_starts_without_a_registry_read(self) -> None:
        self.use_test_parent()
        policy = worker_panes.worker_policy(models_registry.LaunchSettings("codex", "gpt-fixture", "high", ""))
        name = staff.WorkerName.parse("i1716-00e4a339-6-caller-policy")
        with patch.object(models_registry, "launch_snapshot", side_effect=OSError("cannot read models.conf")) as read:
            result = worker_panes.start_or_resume(self.parent.id, name, "impl", policy=policy)
        read.assert_not_called()
        self.assertIsInstance(result, worker_panes.OpenWorker)
        self.assertEqual(len(self.world.launches), 1)

    def resume_fixture(self) -> tuple[staff.StaffRow, Path, str]:
        row = self.worker("resume-worker")
        self.world.add(row, "w1:p1")
        self.world.locations["w1:p0"]["agent_session"] = {"value": self.parent.current_session}
        self.world.locations["w1:p1"]["agent_session"] = {"value": row.current_session}
        self.dispatch(row, "impl")
        path = self.root / "run/progress_history_state.json"
        fields = cast(dict[str, object], json.loads(path.read_text()))
        passes = cast(dict[str, dict[str, object]], fields["pass"])
        passes[row.name]["launcher_command"] = ["bash", "assign.sh", "saved prompt.md"]
        write_text_atomic(path, json.dumps(fields))
        backend = staff.backend(row)
        assert isinstance(backend, staff.ClaudeBackend)
        return row, worker_admission.transcript_source(row, backend), "dispatch-" + row.name

    def test_restore_continues_a_submitted_dispatch_in_the_worker_conversation(self) -> None:
        from scripts.production import worker
        row, source, dispatch = self.resume_fixture()
        text = f'Read the unchanged prompt file "saved prompt.md". End your final reply with DONE {dispatch}. '
        write_text_atomic(source, json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n")
        with (patch.object(self.world, "prompt", wraps=self.world.prompt) as prompt,
              patch.object(progress_history, "active_dispatch", wraps=progress_history.active_dispatch) as records,
              patch.object(worker_admission, "transcript_entries", wraps=worker_admission.transcript_entries) as transcripts,
              patch.object(unit_runs, "held_by_session") as searches):
            self.assertEqual(worker.restore(self.parent.id, record=staff.snapshot(),
                runs={str(self.parent.current_session): [str(self.root / "run")]}), worker.ExitCode.OK)
        prompt.assert_called_once()
        self.assertEqual(prompt.call_args.args[0], "w1:p1")
        text = cast(str, prompt.call_args.args[1])
        self.assertIn("Continue pass " + dispatch, text)
        self.assertNotIn("assign.sh", text)
        self.assertEqual(prompt.call_args.kwargs["target"], row.current_session)
        self.assertEqual((records.call_count, transcripts.call_count, searches.call_count), (1, 1, 0))

    def test_restore_skips_busy_workers_and_dispatches_closed_before_delivery(self) -> None:
        from scripts.production import worker
        row, source, dispatch = self.resume_fixture()
        text = f'End your final reply with DONE {dispatch}.'
        write_text_atomic(source, json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n")
        lock = worker_panes.worker_lock
        for cause in ("working", "closed"):
            with self.subTest(cause=cause):
                self.world.locations["w1:p1"]["agent_status"] = "working" if cause == "working" else "idle"

                @contextmanager
                def close_before_read(parent: staff.StaffId, name: staff.WorkerName) -> Generator[worker_panes.WorkerLockHold | worker_panes.Kept]:
                    with lock(parent, name) as hold:
                        if cause == "closed":
                            self.dispatch(row, "impl", completed=True)
                        yield hold

                with (patch.object(worker_panes, "worker_lock", side_effect=close_before_read),
                      patch.object(self.world, "prompt", wraps=self.world.prompt) as prompt):
                    self.assertEqual(worker.restore(self.parent.id, record=staff.snapshot(),
                        runs={str(self.parent.current_session): [str(self.root / "run")]}), worker.ExitCode.OK)
                prompt.assert_not_called()

        for live in (True, False):
            with self.subTest(cause="idle worker has no active dispatch", live=live):
                idle = self.worker("idle-restore-" + str(live))
                pane = "w1:p-idle-" + str(live)
                self.world.add(idle, pane, live=live)
                launches = list(self.world.launches)
                with patch.object(self.world, "prompt", wraps=self.world.prompt) as prompt:
                    self.assertEqual(worker.restore(self.parent.id, record=staff.snapshot(), only=frozenset({idle.id}),
                        runs={str(self.parent.current_session): [str(self.root / "run")]}), worker.ExitCode.OK)
                prompt.assert_not_called()
                self.assertNotIn(pane, self.world.locations)
                self.assertIn((pane, "terminal-" + pane), self.world.closed)
                self.assertEqual(self.world.launches, launches)
                self.assertEqual(staff.by_id(idle.id), idle)

    def test_restore_checks_the_transcript_before_offering_an_unsubmitted_assignment(self) -> None:
        from scripts.production import worker
        _row, _source, dispatch = self.resume_fixture()
        with (patch.object(self.world, "prompt", wraps=self.world.prompt) as prompt,
              patch.object(progress_history, "active_dispatch", wraps=progress_history.active_dispatch) as records,
              patch.object(worker_admission, "transcript_entries", wraps=worker_admission.transcript_entries) as transcripts):
            self.assertEqual(worker.restore(self.parent.id, record=staff.snapshot(),
                runs={str(self.parent.current_session): [str(self.root / "run")]}), worker.ExitCode.OK)
        prompt.assert_called_once()
        self.assertEqual(prompt.call_args.args[0], "w1:p0")
        text = cast(str, prompt.call_args.args[1])
        self.assertIn("bash assign.sh 'saved prompt.md'", text)
        self.assertIn(dispatch, text)
        self.assertEqual(prompt.call_args.kwargs["target"], self.parent.current_session)
        self.assertEqual((records.call_count, transcripts.call_count), (1, 1))

    def test_director_resume_uses_the_same_receipt_rule(self) -> None:
        from scripts.production import worker
        from scripts.lib.resume_message import BusyPass, PaneWorkerResume, UnsubmittedAssignment
        row, source, dispatch = self.resume_fixture()
        for receipt in ("unsubmitted", "submitted", "complete"):
            with self.subTest(receipt=receipt):
                text = f'End your final reply with DONE {dispatch}.'
                entries = [] if receipt == "unsubmitted" else [{"type": "user", "message": {"role": "user", "content": text}}]
                if receipt == "complete":
                    entries.append({"type": "assistant", "message": {"role": "assistant", "content": "DONE " + dispatch}})
                write_text_atomic(source, "".join(json.dumps(entry) + "\n" for entry in entries))
                with patch.object(worker_admission, "transcript_entries", wraps=worker_admission.transcript_entries) as reads:
                    result = worker.resume_workers(self.parent.id, staff.snapshot())
                self.assertEqual(reads.call_count, 1)
                self.assertEqual(result.results, [])
                turn = (UnsubmittedAssignment(dispatch, ("bash", "assign.sh", "saved prompt.md"))
                        if receipt == "unsubmitted" else BusyPass(dispatch))
                self.assertEqual(result.panes, [PaneWorkerResume(row.id, turn)] if receipt != "complete" else [])

    def test_restore_and_own_resume_leave_closed_dispatches_without_a_note(self) -> None:
        from scripts.production import worker
        from scripts.lib.resume_message import NoOwnPass
        row, source, dispatch = self.resume_fixture()
        for status in ("done", "done-after-chat", "done-stage-two", "completed", "error", "canceled", "interrupted"):
            with self.subTest(status=status):
                path = self.root / "run/progress_history_state.json"
                fields = cast(dict[str, object], json.loads(path.read_text()))
                passes = cast(dict[str, dict[str, object]], fields["pass"])
                passes[row.name]["status"] = "active" if status.startswith("done") else status
                write_text_atomic(path, json.dumps(fields))
                if status.startswith("done"):
                    self.reply_to_dispatch(row, worker_panes.stage_two_completion_id(dispatch)
                                           if status == "done-stage-two" else dispatch)
                    if status == "done-after-chat":
                        write_text_atomic(source, source.read_text() + json.dumps({"type": "assistant",
                            "message": {"role": "assistant", "content": "Later chat."}}) + "\n")
                else:
                    write_text_atomic(source, "")
                with patch.object(self.world, "prompt", wraps=self.world.prompt) as prompt:
                    self.assertEqual(worker.restore(self.parent.id, record=staff.snapshot(),
                        runs={str(self.parent.current_session): [str(self.root / "run")]}), worker.ExitCode.OK)
                    prompt.assert_not_called()
                self.assertIsInstance(worker.own_pass(row, staff.snapshot()), NoOwnPass)

    def dispatch(self, row: staff.StaffRow, role: staff.WorkerRole, *, completed: bool = False) -> None:
        run = self.root / "run"
        run.mkdir(exist_ok=True)
        write_text_atomic(run / "progress_history_state.json", json.dumps({"owner_staff_id": str(self.parent.id), "pass": {
            row.name: {"instance_id": "dispatch-" + row.name, "worker_id": row.id,
                       "team_slot": row.name, "kind": role, "status": "completed" if completed else "active"}}}))

    def completed_dispatch(self, row: staff.StaffRow, role: staff.WorkerRole) -> None:
        self.dispatch(row, role, completed=True)
        self.reply_to_dispatch(row, "dispatch-" + row.name)

    def reply_to_dispatch(self, row: staff.StaffRow, dispatch_id: str) -> None:
        final_reply(row, "The task is complete.\nDONE " + dispatch_id)

    def record_command(self, *arguments: str, at: int) -> None:
        with (patch.dict(os.environ, {"UNIT_PASS_OWNER": "launcher", "UNIT_TEAM_ROLE": "impl",
                  "UNIT_NOW_EPOCH": str(at), "CODEX_THREAD_ID": self.parent.current_session,
                  "UNIT_HISTORY_DIR": str(self.root / "history"), "UNIT_SYNC_WRITES": "0"}),
              patch.object(sys, "argv", ["progress_history.py", *arguments, "--session-dir", os.environ["UNIT_RUN_DIR"]]),
              redirect_stdout(io.StringIO())):
            progress_history.main()

    def run_state(self) -> Path:
        run = Path(os.environ["UNIT_RUN_DIR"])
        state = run / "progress_history_state.json"
        if not state.exists():
            name = work_name.legacy_work_name(self.parent.current_session, "earlier")
            directory = run / "phases/earlier"
            directory.mkdir(parents=True, exist_ok=True)
            write_text_atomic(directory / work_name.WORK_NAME_FILE, name)
            history = prepare_recorder_history(run / "history.jsonl")
            write_text_atomic(state, json.dumps({"owner_staff_id": self.parent.id, "working_dir": str(self.root),
                "open_phases": [{"id": "earlier", "title": "Earlier", "instance_id": "earlier-phase", "started_at": 1,
                                 "status": "active"}], "pass": {}, "events": [],
                "history_file": str(history),
                "main_agent": {"session_id": self.parent.current_session, "family": "claude",
                               "model": "fixture", "effort": "high"}}))
        return run

    def recorded_dispatch(self, row: staff.StaffRow, status: Literal["completed", "error"], *, at: int) -> str:
        run = self.run_state()
        prompt = run / "prompt.md"
        write_text_atomic(prompt, "Preserve the source behavior.\n")
        with patch.dict(os.environ, {"UNIT_NOW_EPOCH": str(at), "CODEX_THREAD_ID": self.parent.current_session}):
            dispatch = progress_history.begin_dispatch(run, slot="impl", phase="earlier", role="impl",
                worker_name=row.name, worker_id=row.id, launcher_command=[], prompt=prompt, kind="impl", lens="")
        self.record_command("finish-pass", "--status", status, at=at + 1)
        self.reply_to_dispatch(row, dispatch)
        return dispatch

    def test_canceled_orphaned_pass_allows_an_idle_worker_to_close(self) -> None:
        cases = (("canceled", "idle"), ("canceled", "done"), ("interrupted", "idle"), ("interrupted", "done"))
        expected: list[tuple[str, str]] = []
        for index, (status, agent_status) in enumerate(cases, start=1):
            with self.subTest(status=status, agent_status=agent_status):
                row = self.worker(f"impl-{index}")
                pane = f"w1:p{index}"
                self.world.add(row, pane)
                self.world.locations[pane]["agent_status"] = agent_status
                run = self.run_state()
                prompt = run / "prompt.md"
                write_text_atomic(prompt, "Preserve the source behavior.\n")
                _ = progress_history.begin_dispatch(run, slot="impl", phase="earlier", role="impl",
                    worker_name=row.name, worker_id=row.id, launcher_command=[], prompt=prompt, kind="impl", lens="")
                before = self.staff_state()
                self.record_command("finish-pass", "--status", status, "--orphaned-launcher", at=3)
                if status == "canceled":
                    self.assertEqual(self.world.closed, [*expected, (pane, "terminal-" + pane)])
                result = worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name))
                self.assertIsInstance(result, worker_panes.Closed)
                expected.append((pane, "terminal-" + pane))
                self.assertEqual(self.world.closed, expected)
                self.assertEqual(self.staff_state(), before)

    def test_interrupted_pass_with_a_delivery_releases_only_an_idle_pane(self) -> None:
        row = self.worker()
        pane = "w1:p1"
        self.world.add(row, pane)
        run = self.run_state()
        prompt = run / "prompt.md"
        line = "Continue the task."
        write_text_atomic(prompt, line + "\n")
        dispatch = progress_history.begin_dispatch(run, slot="impl", phase="earlier", role="impl",
            worker_name=row.name, worker_id=row.id, launcher_command=[], prompt=prompt, kind="impl", lens="")
        progress_history.save_dispatch_delivery(run, dispatch,
            pass_recorder.DispatchDelivery(line, dispatch, str(run / "reply.md")))
        source = worker_admission.transcript_source(row, staff.ClaudeBackend())
        write_text_atomic(source, json.dumps({"type": "user", "message": {"role": "user", "content": line}}) + "\n")
        self.record_command("finish-pass", "--status", "interrupted", "--orphaned-launcher", at=3)
        saved = worker_panes.worker_pass(row, run)
        self.assertEqual(saved.get("status"), "interrupted")
        self.assertEqual(pass_recorder.dispatch_delivery(saved).line, line)

        for status in ("idle", "done", "working", "blocked"):
            with self.subTest(status=status):
                self.world.locations[pane]["agent_status"] = status
                observed = self.observation(row)
                assert isinstance(observed, worker_panes.OpenWorker)
                expected = (worker_panes.CloseAllowed() if status in ("idle", "done")
                            else worker_panes.Kept(f"agent state is {status}"))
                self.assertEqual(worker_panes.can_close(observed, run=worker_panes.DispatchRun(run)), expected)

    def test_held_pass_ends_only_when_the_worker_turn_ended_and_its_process_is_gone(self) -> None:
        from scripts.production import worker

        run = self.run_state()
        prompt = run / "prompt.md"
        line = "Continue the task."
        write_text_atomic(prompt, line + "\n")
        rows = {family: self.worker(f"held-{family}", family=family) for family in ("codex", "claude")}
        for row in rows.values():
            dispatch = progress_history.begin_dispatch(run, slot=row.name, phase="earlier", role="impl",
                worker_name=row.name, worker_id=row.id, launcher_command=[], prompt=prompt, kind="impl", lens="")
            progress_history.save_dispatch_delivery(run, dispatch,
                pass_recorder.DispatchDelivery(line, dispatch, str(run / f"{row.name}-reply.md")))
        codex = rows["codex"]
        ended = worker_panes.TranscriptTurnEvent(time.time(), "")
        running = worker_panes.TranscriptTurnEvent(time.time(), None)
        stopped = herdr.StoppedConversation()
        live = herdr.LiveConversation("codex", (os.getpid(),))
        waiting = "submitted pass awaits completion"
        cases = ((codex, waiting, ended, stopped, True),
                 (codex, worker_panes.CompletionRecovery.WAITING_ON_REPLY, ended, stopped, True),
                 (codex, waiting, running, stopped, False),
                 (codex, waiting, None, stopped, False),
                 (codex, waiting, ended, live, False),
                 (codex, worker_panes.CompletionRecovery.WAITING_ON_RUNS, ended, stopped, False),
                 (codex, waiting, ended, herdr.UnknownConversation("unknown process"), False),
                 (rows["claude"], waiting, ended, stopped, False))
        for row, reason, events, observed, released in cases:
            with (self.subTest(row=row.name, reason=reason, events=events, observed=type(observed).__name__),
                  patch.object(worker, "pass_reply_evidence", return_value=worker_panes.Kept(reason)),
                  patch.object(worker_panes, "last_transcript_turn_event", return_value=events),
                  patch.object(herdr, "read_conversation", return_value=observed) as process):
                state = worker_panes.worker_dispatch_state(row, run)
                self.assertEqual(state, worker_panes.ReleasedWorkerPass.WORKER_ENDED if released
                                 else worker_panes.DispatchHoldsWorker(reason))
                # The process is read only after the cheap transcript tail shows a turn end.
                self.assertEqual(process.called, row is codex and events is ended
                                 and reason is not worker_panes.CompletionRecovery.WAITING_ON_RUNS)

    def test_reverse_transcript_lines_keep_byte_offsets_across_blocks(self) -> None:
        data = "α\n\nlong record\ntorn".encode()
        for size in (1, 3, 7, 64):
            with self.subTest(size=size), patch.object(worker_panes, "TRANSCRIPT_TAIL_CHUNK", size):
                self.assertEqual(list(worker_panes.reverse_transcript_lines(io.BytesIO(data))),
                                 [(4, b"long record"), (3, b""), (0, "α".encode())])

    def test_result_cursor_uses_only_the_line_and_its_end_offset(self) -> None:
        source = self.root / "results.jsonl"
        line = b'{"type":"user","message":{"content":"Detached run: test"}}\n'
        before = b'{"type":"user","message":{"content":"Work."}}\n'
        _ = source.write_bytes(b'{}\n' + before + line)
        with patch.object(json, "dumps", side_effect=AssertionError("The reader serialized a transcript record.")):
            full = list(worker_panes.transcript_record_cursors(source, "test", lambda _: worker_panes.PromptMatch.NONE))
            tail = list(worker_panes.transcript_record_cursors(source, "test", lambda text:
                worker_panes.PromptMatch.CURRENT if text == "Work." else worker_panes.PromptMatch.NONE))
        self.assertEqual(tail, full[1:])
        self.assertEqual(tail[-1][1], worker_panes.TranscriptCursor("test", source.stat().st_size, sha256(line).hexdigest()))
        old = {"stream": "test", "position": 3, "prefix": "a" * 64}
        self.assertEqual(worker_panes.TranscriptCursor.from_json(old), worker_panes.NoTranscriptTurn.UNRECORDED)

    def test_cursor_keeps_the_same_position_before_and_after_the_newline(self) -> None:
        source = self.root / "last.jsonl"
        line = b'{"type":"user","message":{"content":"Work."}}'
        expected = worker_panes.TranscriptCursor("test", len(line) + 1, sha256(line + b"\n").hexdigest())
        for match in (worker_panes.PromptMatch.CURRENT, worker_panes.PromptMatch.NONE):
            for ending in (b"", b"\n"):
                _ = source.write_bytes(line + ending)
                records = worker_panes.transcript_record_cursors(source, "test", lambda _: match)
                self.assertEqual(next(records)[1], expected)
                records.close()

    def test_last_transcript_turn_event_reads_back_only_to_the_last_turn_event(self) -> None:
        source = self.root / "rollout-held.jsonl"
        start = datetime(2026, 12, 18, tzinfo=timezone.utc)

        def record(seconds: int, kind: str) -> str:
            stamp = (start + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")
            return json.dumps({"timestamp": stamp, "type": "event_msg", "payload": {"type": kind}}) + "\n"

        cases = (((record(1, "task_started"), record(2, "task_complete"), record(3, "token_count")), 0, ""),
                 ((record(1, "task_started"), record(2, "task_complete"), record(3, "task_started")), 0, None),
                 ((record(1, "task_started"), record(2, "turn_aborted")), 0, ""),
                 ((record(1, "task_started"), record(2, "task_complete")), 5, "none"),
                 ((record(1, "task_started"), record(2, "task_complete")[:-1]), 0, "none"))
        for lines, since, error in cases:
            with self.subTest(lines=lines, since=since), patch.object(worker_panes, "TRANSCRIPT_TAIL_CHUNK", 7):
                write_text_atomic(source, "".join(lines))
                found = worker_panes.last_transcript_turn_event(
                    source, file_lock.device_key(source), start.timestamp() + since)
                if error == "none":
                    self.assertIsNone(found)
                else:
                    assert found is not None
                    self.assertEqual(found.error, error)

    def test_interrupted_pass_with_a_held_result_releases_the_worker(self) -> None:
        from scripts.message import send
        from scripts.production import worker

        row = self.worker()
        run = self.run_state()
        prompt = run / "prompt.md"
        line = "Continue the task."
        write_text_atomic(prompt, line + "\n")
        dispatch = progress_history.begin_dispatch(run, slot="impl", phase="earlier", role="impl",
            worker_name=row.name, worker_id=row.id, launcher_command=[], prompt=prompt, kind="impl", lens="")
        progress_history.save_dispatch_delivery(run, dispatch,
            pass_recorder.DispatchDelivery(line, dispatch, str(run / "reply.md")))
        self.record_command("finish-pass", "--status", "interrupted", "--orphaned-launcher", at=3)
        held = worker_panes.Kept(worker_panes.CompletionRecovery.WAITING_ON_REPLY)
        with patch.object(worker, "pass_reply_evidence", return_value=held) as evidence:
            dispatch_state = worker_panes.worker_dispatch_state(row, run)
        self.assertEqual(dispatch_state, worker_panes.ReleasedWorkerPass.ENDED)
        evidence.assert_not_called()

        _ = self.enterContext(patch.object(send, "delivery_timeout", return_value=1.0))
        _ = self.enterContext(patch.object(send, "STATE", self.root / "message-state"))
        _ = write_config_fixture(self.root / "conf/send.conf", "# range: 0.001..\nsession_batch_minutes=15\n")
        _ = write_config_fixture(self.root / "conf/direct.conf", "# range: 1..600\nworker_settle_seconds=1\n")
        cases = ("closed", "stopped", "idle", "live", "working", "late", "queued", "turn")
        for index, state in enumerate(cases, start=2):
            with self.subTest(state=state):
                member = self.worker(f"test{index}", family="codex")
                pane = f"w1:p{index}"
                if state != "closed":
                    self.world.add(member, pane, family="codex", live=state != "stopped")
                self.world.first_turn_timeout = state == "working"
                if state == "working":
                    self.world.locations[pane]["agent_status"] = "working"
                instance = progress_history.begin_dispatch(run, slot="impl", phase="earlier", role="impl",
                    worker_name=member.name, worker_id=member.id, launcher_command=[], prompt=prompt, kind="impl", lens="")
                reply = run / f"{member.name}.md"
                progress_history.save_dispatch_delivery(run, instance,
                    pass_recorder.DispatchDelivery(line, instance, str(reply)))
                messages = [("user_message", line)]
                for number in (1, 2):
                    identity = f"{member.name}-{number}"
                    path = run / "detached_runs" / f"{identity}.json"
                    record: detached_runs.RunRecord = {
                        "run_id": identity, "status": "finished", "worker": member.name, "staff_id": member.id,
                        "session_dir": str(run), "director_dir": str(run), "done_message_file": "", "command": [],
                        "log": str(path.with_suffix(".log")), "label": "verification", "started_at": time.time(),
                        "pid": 0, "exit_code": 0, "pane_dispatch_id": instance, "delivery": f"sent: worker {member.name} at {pane}"}
                    write_text_atomic(path, json.dumps(record))
                    if state == "queued" and number == 2:
                        send.queue_run_result(member.id, identity, "Result: PASS", result_pass=send.LinkedResultPass(instance))
                    else:
                        messages.append(("user_message", f"Detached run: {identity}\nResult: PASS"))
                backend = staff.backend(member)
                assert isinstance(backend, staff.CodexBackend)
                entries = [json.dumps({"type": "event_msg", "payload": {"type": kind, "message": text}})
                           for kind, text in messages]
                # The next result can start a turn before the pane reports it.
                entries.insert(2 if state == "turn" else len(entries), json.dumps({"type": "event_msg", "payload": {"type": "task_complete",
                    "last_agent_message": None, "error": {"message": "Turn failed."}}}))
                if state == "turn":
                    entries.append(json.dumps({"timestamp": datetime.now(timezone.utc).isoformat(),
                        "type": "event_msg", "payload": {"type": "task_started"}}))
                if state == "late":
                    entries.append(json.dumps({"type": "event_msg", "payload": {"type": "agent_message",
                        "message": f"Verified.\nDONE {instance}"}}))
                write_text_atomic(worker_admission.transcript_source(member, backend), "\n".join(entries) + "\n")
                self.record_command("finish-pass", "--status", "interrupted", "--orphaned-launcher", at=3)
                with (patch.object(send, "send", return_value=send.Result("sent", "fixture director")) as notice,
                      redirect_stderr(io.StringIO()) as errors,
                      live_detached_run(run, member) if state == "live" else nullcontext()):
                    with redirect_stderr(io.StringIO()) as admission_errors:
                        selection = worker.admit_dispatch(self.parent.id, staff.WorkerName.parse(member.name),
                            "impl", run / "next.md", session_dir=run, slot="impl", phase="earlier",
                            launcher_command=["assign.sh"], work=progress_history.DispatchWork("impl", "", 0),
                            prompt_source=b"Next assignment.", record=staff.snapshot())
                    code = worker.restore(self.parent.id, only=frozenset({member.id}),
                        runs={str(self.parent.current_session): [str(run)]})
                if state in ("live", "working", "queued", "turn"):
                    self.assertEqual(selection, worker.ExitCode.BUSY, admission_errors.getvalue())
                    if state == "live":
                        self.assertIn(worker.CompletionRecovery.WAITING_ON_RUNS.value, errors.getvalue())
                    else:
                        self.assertEqual(code, worker.ExitCode.UNCERTAIN, errors.getvalue())
                    self.assertIn(pane, self.world.locations)
                    continue
                self.assertIsInstance(selection, pass_recorder.DispatchSelection, admission_errors.getvalue())
                self.assertEqual(code, worker.ExitCode.OK, errors.getvalue())
                self.assertNotIn("awaits a matching DONE", errors.getvalue())
                self.assertNotIn(pane, self.world.locations)
                if state == "late":
                    self.assertIn(f"DONE {instance}", reply.with_name(f"{reply.stem}_late_{instance}.md").read_text())
                else:
                    notice.assert_not_called()

    def test_pass_end_and_restore_close_an_interrupted_worker_without_a_reply_and_keep_a_live_turn(self) -> None:
        from scripts.message import send
        from scripts.production import worker

        _ = self.enterContext(patch.object(send, "delivery_timeout", return_value=1.0))
        _ = self.enterContext(patch.object(send, "send", return_value=send.Result("sent", "fixture director")))
        cases = (("restore", "idle"), ("restore", "done"), ("restore", "working"),
                 ("finish-phase", "idle"), ("finish-phase", "working"), ("finish-run", "idle"))
        for index, (operation, status) in enumerate(cases, start=1):
            with self.subTest(operation=operation, status=status):
                row = self.worker(f"interrupted-{index}")
                pane = f"w1:p{index}"
                self.world.add(row, pane)
                backend = staff.backend(row)
                assert isinstance(backend, staff.ClaudeBackend)
                write_text_atomic(worker_admission.transcript_source(row, backend), "")
                self.world.locations[pane]["agent_status"] = status
                run = self.run_state()
                phase = "earlier"
                if operation in {"finish-phase", "finish-run"}:
                    phase = f"finish-{index}"
                    self.record_command("start-phase", "--phase-id", phase, "--phase-title", "Interrupted", at=1)
                prompt = run / "prompt.md"
                write_text_atomic(prompt, "Preserve the source behavior.\n")
                _ = progress_history.begin_dispatch(run, slot="impl", phase=phase, role="impl",
                    worker_name=row.name, worker_id=row.id, launcher_command=[], prompt=prompt, kind="impl", lens="")
                before = self.staff_state()
                if operation == "finish-phase":
                    self.record_command(operation, "--phase-id", phase, "--status", "completed", at=3)
                elif operation == "finish-run":
                    self.record_command(operation, "--status", "completed", at=3)
                else:
                    self.record_command("finish-pass", "--status", "interrupted", "--orphaned-launcher", at=3)
                    self.assertEqual(worker.restore(self.parent.id, only=frozenset({row.id}),
                        runs={str(self.parent.current_session): [str(run)]}), worker.ExitCode.OK)
                self.assertEqual(pane in self.world.locations, status == "working")
                self.assertEqual(self.staff_state(), before)

    def test_unbound_idle_worker_can_close_and_end_its_own_labelled_pane(self) -> None:
        from scripts.production import worker

        row = self.worker("unbound", family="codex")
        current = fixture_runtime_id("unbound-own-launch")
        before = self.staff_state()
        for operation in ("close", "end"):
            with self.subTest(operation=operation):
                self.world.add(row, "w1:p1", family="codex")
                self.world.activate(current, "w1:p1", "codex")
                self.assertIsInstance(self.observation(row), worker_panes.StoppedWorker)
                if operation == "close":
                    self.assertIsInstance(worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name)), worker_panes.Closed)
                    self.assertEqual(self.staff_state(), before)
                else:
                    self.assertEqual(worker.end(self.parent.id, staff.WorkerName.parse(row.name)), worker.ExitCode.OK)
                    self.assertIsNone(staff.by_id(row.id))
        self.assertEqual(self.world.closed, [("w1:p1", "terminal-w1:p1")] * 2)
        self.assertEqual(self.prompts(), [])

    def test_close_waits_for_the_worker_lock_and_closes_without_quit(self) -> None:
        row = self.worker(family="codex")
        self.world.add(row, "w1:p1", family="codex")
        self.world.locations["w1:p1"]["agent_status"] = "idle"
        attempted = Event()
        worker_lock = worker_panes.worker_lock

        @contextmanager
        def acquire(parent: staff.StaffId, name: staff.WorkerName, *, blocking: bool = False
                    ) -> Generator[worker_panes.WorkerLockHold | worker_panes.Kept]:
            self.assertTrue(blocking)
            attempted.set()
            with worker_lock(parent, name, blocking=blocking) as hold:
                yield hold

        before = self.staff_state()
        with ThreadPoolExecutor(max_workers=1) as callers:
            with worker_lock(self.parent.id, staff.WorkerName.parse(row.name)):
                with patch.object(worker_panes, "worker_lock", acquire):
                    result = callers.submit(worker_panes.close, self.parent.id, staff.WorkerName.parse(row.name))
                    self.assertTrue(attempted.wait(5))
                    self.assertFalse(result.done())
                    self.assertEqual(self.world.closed, [])
            self.assertIsInstance(result.result(timeout=5), worker_panes.Closed)
        self.assertEqual(self.staff_state(), before)
        self.assertEqual(self.world.closed, [("w1:p1", "terminal-w1:p1")])
        self.assertEqual((self.world.stops, self.prompts()), ([], []))

    def test_first_admission_uses_the_parent_run_when_two_runs_exist(self) -> None:
        first = self.worker_run("a-first", "unit", self.parent.current_session)
        _ = self.worker_run("z-second", "unit", self.parent.current_session)
        result = self.start("new-worker")
        self.assertIsInstance(result, worker_panes.OpenWorker)
        self.assertEqual(self.world.requests[-1][2]["UNIT_RUN_DIR"], str(first))
        self.assertEqual(self.start("new-worker"), result)
        self.assertEqual(len(self.world.launches), 1)
        assert isinstance(result, worker_panes.OpenWorker)
        foreign = self.root / "foreign-run"
        foreign.mkdir()
        self.write_json(foreign / unit_runs.STATE_FILE, {"owner_staff_id": self.parent.id})
        link = staff.record_path().parent / "dispatches" / result.row.id
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(foreign / unit_runs.STATE_FILE)
        self.assertEqual(worker_panes.worker_run(result.row), first)

    def test_worker_admission_keeps_the_parent_run_when_no_run_is_supplied(self) -> None:
        first = self.worker_run("a-first", "unit", self.parent.current_session, director_run=True)
        supplied = self.worker_run("z-supplied", "unit", self.parent.current_session)
        for name, value, expected in (("implicit", "", first), ("explicit", str(supplied), supplied)):
            with (self.subTest(supplied=value),
                  patch.dict(os.environ, {"UNIT_RUN_DIR": value, "PLAN_DELEGATE_BOARD_DIR": ""})):
                opened = self.start(name)
                self.assertIsInstance(opened, worker_panes.OpenWorker)
                assert isinstance(opened, worker_panes.OpenWorker)
                self.assertEqual(self.world.requests[-1][2]["UNIT_RUN_DIR"], str(expected))
                directories = worker_panes.worker_run_directories(staff.snapshot())
                self.assertEqual(directories.by_worker[opened.row.id][0], expected)

    def pass_run_workers(self) -> tuple[list[staff.StaffRow], Path, Path]:
        rows = [self.worker(name, family="codex") for name in ("first", "second", "third")]
        primary = self.worker_run("a-primary", "unit", self.parent.current_session, director_run=True,
            passes=tuple({"worker_id": row.id, "instance_id": f"new-{row.name}", "started_at": 20} for row in rows))
        older = self.worker_run("b-older", "unit", self.parent.current_session,
            passes=({"worker_id": rows[0].id, "instance_id": "old-first", "started_at": 10},))
        for row in rows:
            link = staff.record_path().parent / "dispatches" / row.id
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(primary / unit_runs.STATE_FILE)
        return rows, primary, older

    def test_pass_runs_read_each_run_once_for_all_workers(self) -> None:
        rows, primary, older = self.pass_run_workers()
        record = staff.snapshot()
        expected = {row.id: worker_panes.worker_pass_runs(row, worker_panes.worker_run(row, record=record), record)
                    for row in rows}
        reads: list[Path] = []
        run_state = worker_panes.run_state

        def counted(run: Path) -> dict[str, object]:
            reads.append(run)
            return run_state(run)

        with patch.object(worker_panes, "run_state", side_effect=counted):
            pass_runs = worker_panes.PassRuns(record)
            found = {row.id: pass_runs.of(row) for row in rows}
        self.assertEqual(found, expected)
        self.assertEqual(found[rows[0].id], (primary, older))
        self.assertEqual(found[rows[1].id], (primary,))
        self.assertCountEqual(reads, set(reads))

    def test_worker_directories_index_passes_once_and_keep_run_order_on_a_tie(self) -> None:
        rows, primary, older = self.pass_run_workers()
        record = staff.snapshot()
        read_state = worker_panes.run_state

        def read(run: Path) -> dict[str, object]:
            fields = read_state(run)
            if run == older:
                fields["pass"] = {
                    "first": {"worker_id": rows[0].id, "instance_id": "tie", "started_at": 20},
                    "second": {"worker_id": rows[1].id, "instance_id": "newest", "started_at": 30},
                }
            return fields

        with patch.object(worker_panes, "_passes", wraps=getattr(worker_panes, "_passes")) as passes:
            found = worker_panes.worker_run_directories(record, read=read).by_worker
        self.assertEqual([found[row.id][0] for row in rows], [primary, older, primary])
        self.assertEqual(passes.call_count, 2)

    def test_worker_directory_discovery_reuses_the_run_states_for_pass_lookup(self) -> None:
        rows, primary, older = self.pass_run_workers()
        with patch.object(worker_panes, "run_state", wraps=worker_panes.run_state) as read:
            found = worker_panes.worker_run_directories(staff.snapshot()).by_worker
        self.assertEqual(found[rows[0].id][:2], (primary, older))
        paths = [call.args[0] for call in read.call_args_list]
        self.assertEqual(paths.count(primary), 1)
        self.assertEqual(paths.count(older), 1)

    def test_detached_directories_keep_older_runs_and_links_without_ranking_passes(self) -> None:
        rows, primary, older = self.pass_run_workers()
        (older / worker_lifecycle.DETACHED_RUNS_DIR).mkdir()
        linked = self.root / "linked"
        linked.mkdir()
        self.write_json(linked / unit_runs.STATE_FILE, {unit_runs.OWNER_FIELD: self.parent.id})
        link = staff.record_path().parent / "dispatches" / rows[0].id
        link.unlink()
        link.symlink_to(linked / unit_runs.STATE_FILE)
        with (patch.object(worker_panes, "run_state", wraps=worker_panes.run_state) as read,
              patch.object(worker_panes, "_passes", side_effect=AssertionError("a pass was read"))):
            found = worker_panes.worker_detached_directories(staff.snapshot()).by_worker
        self.assertEqual(set(found[rows[0].id]), {primary, older, linked, unit_runs.staff_run_folder(self.parent.id)})
        self.assertEqual(set(found[rows[1].id]), {primary, older, unit_runs.staff_run_folder(self.parent.id)})
        self.assertNotIn(call(linked), read.call_args_list)

    def test_run_index_keeps_root_order_and_reads_a_linked_run_once(self) -> None:
        _, primary, older = self.pass_run_workers()
        alias = self.root / "0-linked"
        alias.symlink_to(primary, target_is_directory=True)
        record = staff.snapshot()
        with patch.object(worker_panes, "run_state", wraps=worker_panes.run_state) as read:
            found = worker_panes.parent_run_index(record, read=read)
        self.assertEqual([path for path in found[self.parent.current_session] if Path(path).resolve() in {primary, older}],
                         [str(alias), str(older)])
        paths = [call.args[0] for call in read.call_args_list]
        self.assertIn(alias, paths)
        self.assertNotIn(primary, paths)

    def test_workers_sharing_a_dispatch_run_rank_each_pass_once(self) -> None:
        rows, primary, older = self.pass_run_workers()
        with patch.object(worker_panes, "_pass_started_at", wraps=getattr(worker_panes, "_pass_started_at")) as started:
            found = worker_panes.worker_run_directories(staff.snapshot()).by_worker
        self.assertEqual([found[row.id][0] for row in rows], [primary, primary, primary])
        self.assertIn(older, found[rows[0].id])
        self.assertEqual(started.call_count, 4)

    def test_dispatch_checks_of_many_workers_read_staff_and_each_run_state_once(self) -> None:
        rows, primary, older = self.pass_run_workers()
        record = staff.snapshot()
        expected = [tuple(progress_history.active_dispatch(row.id, run) for run in worker_panes.PassRuns(record).of(row))
                    for row in rows]
        reads: list[Path] = []
        run_state = worker_panes.run_state

        def counted(run: Path) -> dict[str, object]:
            reads.append(run)
            return run_state(run)

        with (patch.object(worker_panes, "run_state", side_effect=counted),
              patch.object(staff, "snapshot", side_effect=AssertionError("use the supplied staff"))):
            pass_runs = worker_panes.PassRuns(record)
            found = [pass_runs.dispatches(row) for row in rows]
        self.assertEqual(found, expected)
        self.assertEqual(len(found[0]), 2)
        self.assertCountEqual(reads, set(reads))
        self.assertLessEqual({primary, older}, set(reads))

    def test_one_worker_pass_lookup_reads_only_its_own_dispatch_link(self) -> None:
        rows, primary, _older = self.pass_run_workers()
        record = staff.snapshot()
        links = staff.record_path().parent / "dispatches"
        readlink = os.readlink
        read: list[str] = []

        def recorded(path: str | Path) -> str:
            if Path(path).parent == links:
                read.append(Path(path).name)
            return readlink(path)

        with patch.object(os, "readlink", side_effect=recorded):
            self.assertEqual(worker_panes.worker_pass_runs(rows[1], primary, record), (primary,))
        self.assertEqual(set(read), {rows[1].id})

    def test_worker_run_checks_the_recorded_dispatch_with_the_supplied_staff(self) -> None:
        row = self.worker("before-rename")
        _ = self.recorded_dispatch(row, "completed", at=20)
        linked = self.root / "run"
        _ = self.worker_run("older-run", "unit", self.parent.current_session, director_run=True,
            passes=({"worker_id": row.id, "instance_id": "older-dispatch", "started_at": 10},))
        _ = staff.rename(row.id, "after-rename")
        record = staff.snapshot()
        with patch.object(staff, "local_snapshot", side_effect=AssertionError("use the supplied staff")):
            self.assertEqual(worker_panes.worker_run(row, record=record), linked)

    def test_close_uses_the_newest_pass_when_an_older_short_slot_is_last(self) -> None:
        cases = ((10, 20, False), (None, -1, False), ("later", -1, False), (10, 20, True))
        for index, (older_start, newest_start, foreign_worker) in enumerate(cases, start=1):
            with self.subTest(older_start=older_start, foreign_worker=foreign_worker):
                row = self.worker("test" if foreign_worker else f"claude-queue-test-{index}")
                pane = f"w1:p{index}"
                self.world.add(row, pane)
                self.completed_dispatch(row, "impl")
                run = self.root / "run"
                path = run / "progress_history_state.json"
                state = cast(dict[str, object], json.loads(path.read_text()))
                passes = cast(dict[str, dict[str, object]], state["pass"])
                newest = passes[row.name]
                newest["started_at"] = newest_start
                own_pass = dict(newest)
                older: dict[str, object] = {"instance_id": "older-dispatch", "worker_id": row.id,
                    "team_slot": "test", "kind": "impl", "status": "completed"}
                if older_start is not None:
                    older["started_at"] = older_start
                if foreign_worker:
                    newest.update(worker_id=fixture_runtime_id("foreign-pass-worker"), team_slot="test", instance_id="foreign-dispatch",
                                  status="active", started_at=30)
                else:
                    passes["test"] = older
                write_text_atomic(path, json.dumps(state))
                first = self.worker_run("a-old", "unit", self.parent.current_session, director_run=True,
                    passes=(own_pass if foreign_worker else {"worker_name": row.name, "status": "active", "kind": "review",
                             "instance_id": "older-run-dispatch", "started_at": -10},))
                self.assertEqual(worker_panes.worker_pass(row, run), {} if foreign_worker else newest)
                self.assertEqual(worker_panes.worker_run(row), first if foreign_worker else run)
                closed = worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name))
                self.assertIsInstance(closed, worker_panes.Closed)
                self.assertEqual(self.world.stops, [])
                self.assertIn((pane, "terminal-" + pane), self.world.closed)
                self.assertNotIn(pane, self.world.locations)

    def test_a_worker_can_close_after_its_completed_pass_crosses_a_phase_boundary(self) -> None:
        opened = self.start()
        assert isinstance(opened, worker_panes.OpenWorker)
        dispatch = self.recorded_dispatch(opened.row, "completed", at=10)
        self.reply_to_dispatch(opened.row, worker_panes.stage_two_completion_id(dispatch))
        self.record_command("finish-phase", "--status", "completed", at=12)
        self.record_command("start-phase", "--phase-id", "later", "--phase-title", "Later", at=13)
        self.assertEqual(worker_panes.worker_pass(opened.row, self.root / "run"), {})
        closed = worker_panes.close(self.parent.id, staff.WorkerName.parse(opened.row.name))
        self.assertIsInstance(closed, worker_panes.Closed)
        self.assertEqual(self.world.stops, [])
        self.assertEqual(self.world.closed, [(opened.pane, opened.terminal)])
        self.assertEqual(set(self.world.locations), {"w1:p0"})

    def test_a_newer_error_pass_allows_an_idle_worker_to_close(self) -> None:
        opened = self.start()
        assert isinstance(opened, worker_panes.OpenWorker)
        completed = self.recorded_dispatch(opened.row, "completed", at=10)
        failed = self.recorded_dispatch(opened.row, "error", at=20)
        self.assertNotEqual(failed, completed)
        self.reply_to_dispatch(opened.row, completed)
        self.record_command("finish-phase", "--status", "completed", at=22)
        self.record_command("start-phase", "--phase-id", "later", "--phase-title", "Later", at=23)
        self.assertEqual(worker_panes.worker_pass(opened.row, self.root / "run"), {})
        closed = worker_panes.close(self.parent.id, staff.WorkerName.parse(opened.row.name))
        self.assertIsInstance(closed, worker_panes.Closed)
        self.assertEqual(self.world.stops, [])
        self.assertEqual(self.world.closed, [(opened.pane, opened.terminal)])

    def test_a_completed_pass_in_an_explicit_run_outside_the_run_roots_allows_closure(self) -> None:
        row = self.worker()
        self.world.add(row, "w1:p1")
        self.completed_dispatch(row, "impl")
        directory = self.root / "private" / "explicit-run"
        directory.parent.mkdir()
        directory = (self.root / "run").rename(directory)
        observed = self.observation(row)
        assert isinstance(observed, worker_panes.OpenWorker)
        result = worker_panes.can_close(observed, run=worker_panes.DispatchRun(directory))
        self.assertIsInstance(result, worker_panes.CloseAllowed)
        self.assertEqual(self.world.stops, [])
        self.assertEqual(self.world.closed, [])
        backend = staff.backend(row)
        assert isinstance(backend, (staff.ClaudeBackend, staff.CodexBackend))
        write_text_atomic(worker_admission.transcript_source(row, backend), "")
        progress_history.save_hook_completion(directory, "dispatch-" + row.name, progress_history.HookCompletion("done", ""))
        self.assertEqual(worker_panes.can_close(observed, run=worker_panes.DispatchRun(directory)),
                         worker_panes.Kept("last turn does not end with the dispatch DONE line"))

    def test_a_showrunner_workers_completed_pass_allows_closure(self) -> None:
        self.parent_id = fixture_member("showrunner", name="close-owner").id
        self.world.add(self.parent, "w1:p0")
        row = self.worker("showrunner-worker")
        self.world.add(row, "w1:p1")
        self.completed_dispatch(row, "impl")
        observed = self.observation(row)
        assert isinstance(observed, worker_panes.OpenWorker)
        self.assertIsInstance(worker_panes.can_close(observed), worker_panes.CloseAllowed)
        self.assertEqual(self.world.stops, [])
        self.assertEqual(self.world.closed, [])

    def prompts(self) -> list[tuple[str, ...]]:
        return [command for command in self.world.commands if command[:2] == ("agent", "prompt")]

    def test_dispatch_holder_starts_its_worker_and_keeps_other_operations_out(self) -> None:
        row = self.worker(family="codex")
        self.world.add(row, "w1:p1", live=False)
        name = staff.WorkerName.parse(row.name)
        with worker_panes.worker_lock(self.parent.id, name) as hold:
            assert isinstance(hold, worker_panes.WorkerLockHold)
            opened = worker_panes.start_or_resume(self.parent.id, name, "impl", lock=hold)
            self.assertIsInstance(opened, worker_panes.OpenWorker)
            before = self.staff_state()
            launches = self.world.launches.copy()
            closes = self.world.closed.copy()
            with worker_panes.worker_lock(self.parent.id, name) as competing:
                self.assertIsInstance(competing, worker_panes.Kept)
            refused = worker_panes.start_or_resume(self.parent.id, name, "review")
            self.assertIsInstance(refused, worker_panes.StartRefused)
            self.assertEqual(self.staff_state(), before)
            self.assertEqual(self.world.launches, launches)
            self.assertEqual(self.world.closed, closes)
            self.assertEqual(self.world.stops, [])

    def test_creation_holder_acquires_the_published_fixed_id_lock(self) -> None:
        name = staff.WorkerName.parse("new-worker")
        with worker_panes.worker_lock(self.parent.id, name) as hold:
            assert isinstance(hold, worker_panes.WorkerLockHold)
            result = worker_panes.start_or_resume(self.parent.id, name, "impl", lock=hold)
            self.assertIsInstance(result, worker_panes.OpenWorker)
            assert isinstance(result, worker_panes.OpenWorker)
            self.assertTrue(hold.owns(result.row))
            replacement = staff.native_id(fixture_runtime_id("replacement-native-session"))
            changed = staff.update_current_session(result.row.current_session, replacement)
            self.assertNotEqual(changed.id, changed.current_session)
            with worker_panes.worker_lock(self.parent.id, name) as competing:
                self.assertIsInstance(competing, worker_panes.Kept)
        self.assertEqual(len(self.world.launches), 1)
        self.assertEqual(len(staff.snapshot().find(kind="worker", parent=self.parent.id)), 1)

    def test_creation_lock_refuses_a_second_unpublished_dispatch(self) -> None:
        name = staff.WorkerName.parse("new-worker")
        with worker_panes.worker_lock(self.parent.id, name) as hold:
            assert isinstance(hold, worker_panes.WorkerLockHold)
            with worker_panes.worker_lock(self.parent.id, name) as competing:
                self.assertIsInstance(competing, worker_panes.Kept)
            opened = worker_panes.start_or_resume(self.parent.id, name, "impl", lock=hold)
            self.assertIsInstance(opened, worker_panes.OpenWorker)
        self.assertEqual(len(self.world.launches), 1)

    def test_deadline_waits_for_a_held_worker_lock_and_keeps_out_when_the_time_ends(self) -> None:
        row = self.worker(family="codex")
        name = staff.WorkerName.parse(row.name)
        flock = fcntl.flock
        refusals = 0

        def release_on_third_attempt(handle: int | worker_lifecycle.LockFileDescriptor, operation: int) -> None:
            nonlocal refusals
            if Path(str(cast(object, getattr(handle, "name", "")))).stem == row.id and refusals < 2:
                refusals += 1
                raise BlockingIOError(11, "Resource temporarily unavailable")
            flock(handle, operation)

        with patch.object(fcntl, "flock", side_effect=release_on_third_attempt):
            with worker_panes.worker_lock(self.parent.id, name, deadline=time.monotonic() + TEST_HANG_GUARD_SECS) as waited:
                assert isinstance(waited, worker_panes.WorkerLockHold)
                self.assertTrue(waited.owns(row))
        self.assertEqual(refusals, 2)
        with worker_panes.worker_lock(self.parent.id, name) as hold:
            assert isinstance(hold, worker_panes.WorkerLockHold)
            started = time.monotonic()
            with worker_panes.worker_lock(self.parent.id, name, deadline=started + 0.1) as competing:
                self.assertEqual(competing, worker_panes.Kept("dispatch lock is held"))
            self.assertGreaterEqual(time.monotonic() - started, 0.1)

    def test_published_worker_retries_a_fixed_id_flock_that_clears(self) -> None:
        name = staff.WorkerName.parse("brief-lock")
        flock = fcntl.flock
        attempts = 0

        def acquire(handle: int | worker_lifecycle.LockFileDescriptor, operation: int) -> None:
            nonlocal attempts
            path = Path(str(cast(object, getattr(handle, "name", ""))))
            if path.parent == staff.record_path().parent / "locks" and path.stem != f"{self.parent.id}-{name.value}":
                attempts += 1
                if attempts == 1:
                    raise BlockingIOError(11, "Resource temporarily unavailable")
            flock(handle, operation)

        with worker_panes.worker_lock(self.parent.id, name) as hold:
            assert isinstance(hold, worker_panes.WorkerLockHold)
            with patch.object(fcntl, "flock", side_effect=acquire):
                result = worker_panes.start_or_resume(self.parent.id, name, "astra-reviewer", lock=hold)
            self.assertIsInstance(result, worker_panes.OpenWorker)
            assert isinstance(result, worker_panes.OpenWorker)
            self.assertTrue(hold.owns(result.row))
        self.assertEqual(attempts, 2)
        self.assertEqual(len(self.world.launches), 1)
        self.assertEqual(self.world.closed, [])

    def test_failed_published_worker_closes_its_created_pane_and_keeps_its_row(self) -> None:
        name = staff.WorkerName.parse("held-lock")
        config = self.root / "conf/direct.conf"
        write_text_atomic(config, config.read_text().replace("worker_publish_lock_seconds=15", "worker_publish_lock_seconds=0.05"))
        flock = fcntl.flock

        def acquire(handle: int | worker_lifecycle.LockFileDescriptor, operation: int) -> None:
            path = Path(str(cast(object, getattr(handle, "name", ""))))
            if path.parent == staff.record_path().parent / "locks" and path.stem != f"{self.parent.id}-{name.value}":
                raise BlockingIOError(11, "Resource temporarily unavailable")
            flock(handle, operation)

        with worker_panes.worker_lock(self.parent.id, name) as hold:
            assert isinstance(hold, worker_panes.WorkerLockHold)
            with patch.object(fcntl, "flock", side_effect=acquire):
                result = worker_panes.start_or_resume(self.parent.id, name, "astra-reviewer", lock=hold)
        self.assertIsInstance(result, worker_panes.UncertainWorker)
        assert isinstance(result, worker_panes.UncertainWorker)
        self.assertIn("launch proof is incomplete", result.reason)
        self.assertIn("[Errno 11]", result.reason)
        self.assertEqual(self.world.closed, [("w1:p1", "terminal-w1:p1")])
        self.assertEqual(staff.by_id(result.row.id), result.row)
        self.assertNotEqual(result.row.current_session, "")
        self.assertIsInstance(self.observation(result.row), worker_panes.ClosedWorker)
        resumed = self.start(name.value, "astra-reviewer")
        self.assertIsInstance(resumed, worker_panes.OpenWorker)
        assert isinstance(resumed, worker_panes.OpenWorker)
        self.assertEqual((resumed.row.id, resumed.row.current_session), (result.row.id, result.row.current_session))

    def test_launch_proof_failure_keeps_a_pane_that_already_existed(self) -> None:
        row = self.worker("existing-pane", family="codex")
        self.world.add(row, "w1:p1", live=False, family="codex")
        with patch.object(self.world, "native_session", side_effect=herdr_types.HerdrFailure("launch proof failed")):
            result = self.start(row.name)
        self.assertIsInstance(result, worker_panes.UncertainWorker)
        assert isinstance(result, worker_panes.UncertainWorker)
        self.assertIn("launch proof failed", result.reason)
        self.assertIsInstance(self.world.launches[-1], herdr.ExistingPane)
        self.assertEqual(self.world.closed, [])
        self.assertIn("w1:p1", self.world.locations)
        self.assertIsNotNone(staff.by_id(row.id))

    def test_dispatch_holder_can_change_a_completed_launch_policy(self) -> None:
        opened = self.start()
        assert isinstance(opened, worker_panes.OpenWorker)
        self.completed_dispatch(opened.row, "impl")
        name = staff.WorkerName.parse(opened.row.name)
        with worker_panes.worker_lock(self.parent.id, name) as hold:
            assert isinstance(hold, worker_panes.WorkerLockHold)
            changed = worker_panes.start_or_resume(self.parent.id, name, "review", lock=hold)
        self.assertIsInstance(changed, worker_panes.OpenWorker)
        assert isinstance(changed, worker_panes.OpenWorker)
        self.assertEqual(changed.row, replace(opened.row, role=staff.KnownWorkerRole("review")))
        self.assertEqual(changed.terminal, opened.terminal)
        self.assertEqual(self.world.stops, [opened.row.current_session])
        self.assertEqual(self.world.closed, [])
        self.assertEqual(self.world.requests[-1][1][self.world.requests[-1][1].index("--sandbox") + 1], "read-only")

    def test_policy_change_passes_the_configured_monotonic_deadline_to_stop(self) -> None:
        opened = self.start()
        assert isinstance(opened, worker_panes.OpenWorker)
        self.completed_dispatch(opened.row, "impl")
        config = self.root / "conf/direct.conf"
        write_text_atomic(config, config.read_text().replace("pane_agent_start_seconds=90", "pane_agent_start_seconds=37"))
        before = time.monotonic()
        changed = self.start(role="review")
        after = time.monotonic()
        self.assertIsInstance(changed, worker_panes.OpenWorker)
        self.assertEqual(self.world.stops, [opened.row.current_session])
        self.assertGreaterEqual(self.world.stop_deadlines[-1], before + 37)
        self.assertLessEqual(self.world.stop_deadlines[-1], after + 37)

    def test_close_permission_leaves_the_pane_open_until_close_completes(self) -> None:
        row = self.worker()
        self.world.add(row, "w1:p1", live=False)
        observed = self.observation(row)
        assert isinstance(observed, worker_panes.StoppedWorker)
        self.assertIsInstance(worker_panes.can_close(observed), worker_panes.CloseAllowed)
        self.assertEqual(self.world.closed, [])
        self.assertEqual(set(self.world.locations), {"w1:p0", "w1:p1"})
        self.assertIsInstance(worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name)), worker_panes.Closed)
        self.assertEqual(self.world.closed, [("w1:p1", "terminal-w1:p1")])

    def test_completed_second_review_stage_allows_closure(self) -> None:
        row = self.worker(family="codex")
        self.world.add(row, "w1:p1", family="codex")
        self.completed_dispatch(row, "review")
        backend = staff.backend(row)
        assert isinstance(backend, staff.CodexBackend)
        source = worker_admission.transcript_source(row, backend)
        transcript = source.read_text()
        observed = self.observation(row)
        assert isinstance(observed, worker_panes.OpenWorker)
        cases = (("", False, herdr.AgentStatus.IDLE, False), (".", False, herdr.AgentStatus.IDLE, False),
                 ("", True, herdr.AgentStatus.WORKING, False), ("", True, herdr.AgentStatus.IDLE, False),
                 ("", False, herdr.AgentStatus.IDLE, True), ("", True, herdr.AgentStatus.IDLE, True),
                 ("", True, herdr.AgentStatus.WORKING, True))
        for suffix, user_after, status, hook_done in cases:
            with self.subTest(suffix=suffix, user_after=user_after, status=status, hook_done=hook_done):
                self.dispatch(row, "review", completed=True)
                if hook_done:
                    progress_history.save_hook_completion(self.root / "run", "dispatch-" + row.name,
                                                          progress_history.HookCompletion("done", ""))
                content = transcript.replace(f"DONE dispatch-{row.name}", f"DONE dispatch-{row.name}-2{suffix}")
                if user_after:
                    content += json.dumps({"type": "event_msg", "payload": {
                        "type": "user_message", "message": "The run result needs another turn."}}) + "\n"
                write_text_atomic(source, content)
                state = replace(observed, status=status)
                if user_after:
                    reason = ("agent state is working" if status is herdr.AgentStatus.WORKING
                              else "last turn does not end with the dispatch DONE line")
                    self.assertEqual(worker_panes.can_close(state), worker_panes.Kept(reason))
                else:
                    self.assertIsInstance(worker_panes.can_close(state), worker_panes.CloseAllowed)
                self.assertEqual(self.world.closed, [])

    def test_close_holder_keeps_the_fixed_id_locked_until_row_retirement(self) -> None:
        row = self.worker()
        self.world.add(row, "w1:p1", live=False)
        name = staff.WorkerName.parse(row.name)
        with worker_panes.worker_lock(self.parent.id, name) as hold:
            assert isinstance(hold, worker_panes.WorkerLockHold)
            self.assertIsInstance(worker_panes.close(self.parent.id, name, lock=hold), worker_panes.Closed)
            self.assertEqual(staff.snapshot().by_id(row.id), row)
            with worker_panes.worker_lock(self.parent.id, name) as competing:
                self.assertIsInstance(competing, worker_panes.Kept)
            self.assertEqual(staff.retire(row.id), row)
        self.assertEqual(staff.snapshot().find(kind="worker", parent=self.parent.id), [])
        self.assertEqual(self.world.closed, [("w1:p1", "terminal-w1:p1")])

    def test_dispatch_role_uses_the_known_row_role_without_history(self) -> None:
        row = replace(self.worker("known-role"), role=staff.KnownWorkerRole("review"))
        with patch.object(progress_history, "last_dispatch", side_effect=AssertionError("no history read")):
            self.assertEqual(worker_panes.dispatch_role(row), "review")

    def test_dispatch_role_keeps_an_unknown_row_unavailable_until_the_writer_sets_it(self) -> None:
        row = self.worker("impl2")
        self.assertIsInstance(worker_panes.dispatch_role(row), worker_panes.WorkerRoleUnavailable)
        self.dispatch(row, "astra-reviewer")
        self.assertIsInstance(worker_panes.dispatch_role(row), worker_panes.WorkerRoleUnavailable)
        row = staff.set_worker_role(row.id, staff.KnownWorkerRole("astra-reviewer"))
        self.assertEqual(worker_panes.dispatch_role(row), "astra-reviewer")
        self.assertEqual(staff.snapshot().by_id(row.id), row)

    def test_close_ignores_a_phase_dispatch_lock(self) -> None:
        row = self.worker()
        self.world.add(row, "w1:p1", live=False)
        run = self.root / "run"
        run.mkdir()
        phase = run / "phases/8"
        phase.mkdir(parents=True)
        with (phase / "dispatch.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name))
        self.assertIsInstance(result, worker_panes.Closed)
        self.assertEqual(self.world.closed, [("w1:p1", "terminal-w1:p1")])

    def test_start_rerun_after_launch_proof_keeps_the_same_backend_and_pane(self) -> None:
        first = self.start()
        self.assertIsInstance(first, worker_panes.OpenWorker)
        assert isinstance(first, worker_panes.OpenWorker)
        self.assertEqual(first.created_pane, worker_panes.CreatedWorkerPane(first.terminal))
        self.dispatch(first.row, "impl")
        before = self.staff_state()
        locations = {key: dict(value) for key, value in self.world.locations.items()}
        repeated = self.start()
        assert isinstance(repeated, worker_panes.OpenWorker)
        self.assertIsInstance(repeated.created_pane, worker_panes.NoCreatedWorkerPane)
        self.assertEqual(repeated, first)
        self.assertEqual(self.staff_state(), before)
        self.assertEqual(self.world.locations, locations)
        self.assertEqual(len(self.world.launches), 1)
        self.assertEqual(self.world.stops, [])

        _ = write_registry(self.root / "conf/models.conf",
                           {"roles": {"worker.implement": "claude:opus:high"}}, update=True)
        selected_home = Path.home() / ".claude2"
        caller = claude_catalog_environment(self.root / "caller-claude", {"opus": "claude-opus-caller-fixture"})
        _ = claude_catalog_environment(selected_home, {"opus": "claude-opus-reuse-fixture"})
        policy = worker_panes.worker_policy(models_registry.LaunchSettings("claude", "opus", "high", ""))
        selected = accounts.NamedAccount("claude2", selected_home)
        for status in ("idle", "working"):
            with (self.subTest(status=status, policy="explicit"), patch.dict(os.environ, caller),
                  patch.object(herdr, "launch_prepared_agent", side_effect=self.world.launch_through_herdr)):
                name = staff.WorkerName.parse("catalog-" + status)
                opened = worker_panes.start_or_resume(self.parent.id, name, "impl", account=selected, policy=policy)
                self.assertIsInstance(opened, worker_panes.OpenWorker)
                assert isinstance(opened, worker_panes.OpenWorker)
                arguments = self.world.foreground[opened.pane][2]
                self.assertEqual(arguments[arguments.index("--model") + 1], "claude-opus-reuse-fixture")
                if status == "idle":
                    self.completed_dispatch(opened.row, "impl")
                else:
                    self.dispatch(opened.row, "impl")
                self.world.locations[opened.pane]["agent_status"] = status
                before = self.staff_state(), len(self.world.launches), self.world.stops.copy(), self.world.closed.copy()
                repeated = worker_panes.start_or_resume(self.parent.id, name, "impl", account=selected, policy=policy)
                self.assertEqual(repeated, replace(opened, status=herdr.AgentStatus(status)))
                self.assertEqual((self.staff_state(), len(self.world.launches), self.world.stops, self.world.closed), before)

    def test_open_worker_follows_its_family_account_in_the_same_pane(self) -> None:
        for family in ("codex", "claude"):
            _ = write_registry(self.root / "conf/models.conf", {
                'roles': {'worker.implement': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:xhigh'},
            })
            launches_before = len(self.world.launches)
            stops_before = self.world.stops.copy()
            source_label, target_label = (("codex1", "codex2") if family == "codex" else ("claude2", "claude3"))
            if family == "codex":
                write_codex_account(Path.home() / ".codex2", Path(os.environ["AGENT_NOTES_DIR"]), "codex2")
            else:
                create_staff_launch_claude_account("claude3", "second-worker-fixture@example.invalid")
            first = self.start("account-" + family)
            assert isinstance(first, worker_panes.OpenWorker)
            self.completed_dispatch(first.row, "impl")
            for label in (source_label, target_label):
                destination = Path.home() / f".{label}"
                with (self.subTest(family=family, destination=label),
                      role_map.supplied_role_map(self.account_route(label))):
                    result = self.start(first.row.name)
                assert isinstance(result, worker_panes.OpenWorker)
                self.assertEqual(result.row.id, first.row.id)
                self.assertEqual(result.row.current_session, first.row.current_session)
                self.assertEqual((result.pane, result.terminal), (first.pane, first.terminal))
                if label == source_label:
                    self.assertEqual(result, first)
                    self.assertEqual(len(self.world.launches), launches_before + 1)
                    self.assertEqual(self.world.stops, stops_before)
                else:
                    self.assertEqual(len(self.world.launches), launches_before + 2)
                    self.assertEqual(self.world.launches[-1], herdr.ExistingPane(first.pane, first.terminal))
                    self.assertEqual(self.world.stops, stops_before + [str(first.row.current_session)])
                    key = "CODEX_HOME" if family == "codex" else "CLAUDE_CONFIG_DIR"
                    self.assertEqual(self.world.requests[-1][2][key], str(destination))
                    self.assertIn(str(first.row.current_session), self.world.requests[-1][1])
                self.assertEqual(self.world.closed, [])

    @staticmethod
    def account_route(label: str) -> role_map.RoleMap:
        routes = role_map.read_role_map()
        if label.startswith("codex"):
            return replace(routes, workers=label)
        groups = routes.groups.copy()
        groups["showrunners"] = label
        return replace(routes, groups=groups)

    def test_standalone_start_and_resume_keep_the_recorded_phase_session(self) -> None:
        run = self.run_state()
        opened = self.start()
        assert isinstance(opened, worker_panes.OpenWorker)
        key = "CARGO_BERTH_SESSION_ID"
        expected = work_name.legacy_work_name(self.parent.current_session, "earlier")
        self.assertEqual(self.world.requests[-1][2].get(key), expected)
        entries = pane_launch.read(pane_launch.record_directory() / f"{self.world.session}.json")
        self.assertEqual(entries[opened.pane]["environment"].get(key), expected)

        path = run / "progress_history_state.json"
        state = cast(dict[str, object], json.loads(path.read_text()))
        phases = cast(list[dict[str, object]], state["open_phases"])
        phases.append({"id": "later", "instance_id": "later-phase", "status": "active"})
        write_text_atomic(path, json.dumps(state))
        self.assertTrue(self.world.stop(opened.row, self.world))
        retained = self.start()
        assert isinstance(retained, worker_panes.OpenWorker)
        self.assertEqual(self.world.requests[-1][2].get(key), expected)

        state["pass"] = {opened.row.name: {"instance_id": "dispatch-impl", "worker_id": opened.row.id,
                                         "team_slot": opened.row.name, "kind": "impl", "status": "active",
                                         "phase": {"id": "earlier", "instance_id": "earlier-phase"}}}
        write_text_atomic(path, json.dumps(state))
        self.assertTrue(self.world.stop(retained.row, self.world))
        account = accounts.CodexWorkersAccount("codex2", Path.home() / ".codex2")
        write_codex_account(account.home, Path(os.environ["AGENT_NOTES_DIR"]), account.label)
        with role_map.supplied_role_map(replace(role_map.read_role_map(), workers=account.label)):
            resumed = self.start(account=account)
        assert isinstance(resumed, worker_panes.OpenWorker)
        self.assertEqual((resumed.terminal, resumed.row.current_session), (opened.terminal, opened.row.current_session))
        self.assertEqual(self.world.requests[-1][2].get(key), expected)
        self.assertEqual(self.world.requests[-1][2]["CODEX_HOME"], str(account.home))

    def test_unreadable_launch_environment_without_a_current_dispatch_is_uncertain(self) -> None:
        for status in ("missing", "completed", "refused", "error"):
            with self.subTest(status=status):
                first = self.start("unreadable-" + status)
                assert isinstance(first, worker_panes.OpenWorker)
                if status != "missing":
                    self.dispatch(first.row, "impl")
                    state_path = self.root / "run/progress_history_state.json"
                    state = cast(dict[str, object], json.loads(state_path.read_text()))
                    passes = cast(dict[str, dict[str, object]], state["pass"])
                    passes[first.row.name]["status"] = status
                    write_text_atomic(state_path, json.dumps(state))
                self.world.unreadable_environment.add(self.world.foreground[first.pane][0])
                before = self.staff_state()
                commands = self.world.commands.copy()
                launches = self.world.launches.copy()
                with patch.object(staff, "runtime_id", return_value=self.parent.current_session):
                    code, output, diagnostic = self.command("start-or-resume", first.row.name, "--role", "impl")
                self.assertEqual(code, worker_panes.ExitCode.UNCERTAIN)
                self.assertEqual(output, "")
                self.assertEqual(len(diagnostic.splitlines()), 1)
                self.assertIn("launch environment is unproved", diagnostic)
                self.assertEqual(self.staff_state(), before)
                self.assertEqual(self.world.commands, commands)
                self.assertEqual(self.world.launches, launches)
                self.assertEqual(self.world.stops, [])
                self.assertEqual(self.world.closed, [])

    def test_current_dispatch_reuses_a_worker_with_an_unreadable_launch_environment(self) -> None:
        first = self.start()
        assert isinstance(first, worker_panes.OpenWorker)
        self.dispatch(first.row, "impl")
        self.world.unreadable_environment.add(self.world.foreground[first.pane][0])
        before = self.staff_state()
        repeated = self.start()
        self.assertEqual(repeated, first)
        self.assertEqual(self.staff_state(), before)
        self.assertEqual(len(self.world.launches), 1)
        self.assertEqual(self.world.stops, [])
        self.assertEqual(self.world.closed, [])

    def release_source(self, source: staff.StaffRow,
                       backend: staff.ClaudeBackend | staff.CodexBackend | staff.BackendUnavailable) -> SourceReleased:
        """End the old agent in this fixture's pane server."""
        del backend
        _ = self.world.stop(source, self.world)
        return SourceReleased()

    def start_phase(self, name: str, run: Path, phase: str) -> worker_panes.WorkerStart:
        """Start a worker as an assignment does, with its run and its phase."""
        directory = run / "phases" / phase
        if not work_name.read_work_name(directory):
            directory.mkdir(parents=True, exist_ok=True)
            write_text_atomic(directory / work_name.WORK_NAME_FILE,
                              work_name.legacy_work_name(self.parent.current_session, phase))
        return worker_panes.start_or_resume(self.parent.id, staff.WorkerName.parse(name), "impl",
                                            dispatch_run=worker_panes.DispatchRun(run), phase=phase)

    def test_only_new_work_starts_an_empty_conversation(self) -> None:
        families: tuple[Literal["claude", "codex"], ...] = ("claude", "codex")
        index = 0
        for family in families:
            order = "claude:opus:high, codex:gpt-test:high" if family == "claude" else "codex:gpt-test:high, claude:opus:high"
            _ = write_registry(self.root / "conf/models.conf", {
                'roles': {'worker.' + role: order for role in ("implement", "test", "fix", "review")}})
            for opened in (True, False):
                for work in ("new phase", "new run", "same phase", "restore"):
                    index += 1
                    run = self.root / f"work-{index}"
                    with (self.subTest(family=family, opened=opened, work=work),
                          patch.dict(os.environ, {"UNIT_RUN_DIR": str(run)})):
                        self.world.foreground = {"w1:p0": self.world.foreground["w1:p0"]}
                        row = self.worker(f"impl{index + 1}", family=family)
                        _ = self.run_state()
                        pane = ""
                        if opened:
                            started = self.start_phase(row.name, run, "earlier")
                            assert isinstance(started, worker_panes.OpenWorker), started
                            pane = started.pane
                        dispatch = self.recorded_dispatch(row, "completed", at=10)
                        target = run
                        if work == "new run":
                            target = self.root / f"next-{index}"
                            with patch.dict(os.environ, {"UNIT_RUN_DIR": str(target)}):
                                _ = self.run_state()
                        with patch.object(stop_resume, "release_source", side_effect=self.release_source) as released:
                            result = (self.start(row.name) if work == "restore" else
                                      self.start_phase(row.name, target, "later" if work == "new phase" else "earlier"))
                        assert isinstance(result, worker_panes.OpenWorker), result
                        self.assertEqual((result.row.id, result.row.name, result.row.parent), (row.id, row.name, row.parent))
                        self.assertEqual(staff.by_id(row.id), result.row)
                        self.assertEqual(worker_panes.worker_pass(result.row, run)["instance_id"], dispatch)
                        if work in ("same phase", "restore"):
                            self.assertEqual(result.row.current_session, row.current_session)
                            released.assert_not_called()
                            continue
                        released.assert_called_once()
                        self.assertNotEqual(result.row.current_session, row.current_session)
                        arguments = self.world.requests[-1][1]
                        self.assertNotIn("resume", arguments)
                        self.assertNotIn("--resume", arguments)
                        self.assertNotIn(str(row.current_session), arguments)
                        self.assertNotIn(pane, self.world.locations)
                        backend = staff.backend(row)
                        assert isinstance(backend, (staff.ClaudeBackend, staff.CodexBackend))
                        self.assertTrue(worker_admission.transcript_source(row, backend).is_file())

    def test_failed_publication_of_new_work_continues_at_the_next_assignment(self) -> None:
        run = self.run_state()
        row = self.worker(family="codex")
        _ = self.recorded_dispatch(row, "completed", at=10)
        row = staff.by_id(row.id)
        assert row is not None
        with patch.object(stop_resume, "release_source", side_effect=self.release_source):
            with patch.object(staff, "update_current_session", side_effect=staff.StaffRefused("publication unavailable")):
                failed = self.start_phase(row.name, run, "later")
            self.assertNotIsInstance(failed, worker_panes.OpenWorker)
            self.assertEqual(staff.by_id(row.id), row)
            started = self.start_phase(row.name, run, "later")
        assert isinstance(started, worker_panes.OpenWorker), started
        self.assertEqual(started.row.id, row.id)
        self.assertNotEqual(started.row.current_session, row.current_session)

    def test_unreadable_last_pass_refuses_a_new_conversation(self) -> None:
        run = self.run_state()
        row = self.worker(family="codex")
        _ = self.recorded_dispatch(row, "completed", at=10)
        self.record_command("finish-phase", "--status", "completed", at=12)
        self.record_command("start-phase", "--phase-id", "later", "--phase-title", "Later", at=13)
        row = staff.by_id(row.id)
        assert row is not None
        self.assertIs(worker_panes.last_pass(row, run, "earlier"), worker_panes.LastPass.THIS_PHASE)
        self.assertIs(worker_panes.last_pass(row, run, "later"), worker_panes.LastPass.OTHER_WORK)
        with (run / "history.jsonl").open("a", encoding="utf-8") as ledger:
            _ = ledger.write(f'{{"event_type":"pass_started","worker_id":"{row.id}"\n')
        with patch.object(stop_resume, "release_source", side_effect=self.release_source) as released:
            result = self.start_phase(row.name, run, "later")
        assert isinstance(result, worker_panes.StartRefused), result
        self.assertIs(result.reason, worker_panes.StartRefusal.LAST_PASS_UNREADABLE)
        self.assertEqual(len(result.detail.splitlines()), 1)
        released.assert_not_called()
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(self.world.launches, [])

    def test_policy_change_keeps_the_pane_with_an_unreadable_launch_environment(self) -> None:
        first = self.start()
        assert isinstance(first, worker_panes.OpenWorker)
        _ = self.recorded_dispatch(first.row, "completed", at=10)
        first = replace(first, row=replace(first.row, role=staff.KnownWorkerRole("impl")))
        self.record_command("finish-phase", "--status", "completed", at=12)
        self.record_command("start-phase", "--phase-id", "later", "--phase-title", "Later", at=13)
        self.world.unreadable_environment.add(self.world.foreground[first.pane][0])
        changed = self.start(role="review")
        self.assertIsInstance(changed, worker_panes.OpenWorker)
        assert isinstance(changed, worker_panes.OpenWorker)
        self.assertEqual(changed.row, replace(first.row, role=staff.KnownWorkerRole("review")))
        self.assertEqual(changed.terminal, first.terminal)
        self.assertEqual(self.world.launches[-1], herdr.ExistingPane(first.pane, first.terminal))
        self.assertEqual(len(self.world.launches), 2)
        self.assertEqual(self.world.stops, [str(first.row.current_session)])
        self.assertEqual(self.world.closed, [])
        arguments = self.world.requests[-1][1]
        self.assertEqual(arguments[:2], ["resume", str(first.row.current_session)])
        self.assertEqual(arguments[arguments.index("--sandbox") + 1], "read-only")

    def test_run_handoff_keeps_the_pane_with_the_current_run_environment_once(self) -> None:
        run_a = self.run_state()
        _ = staff.set_run(self.parent.id, staff.OpenRun(run_a))
        row = self.worker("retained", family="codex")
        self.world.add(row, "w1:p1", live=False, family="codex")
        first = self.start(row.name)
        self.assertIsInstance(first, worker_panes.OpenWorker)
        assert isinstance(first, worker_panes.OpenWorker)
        self.assertNotEqual(row.id, row.current_session)
        run_a = Path(os.environ["UNIT_RUN_DIR"])
        self.assertEqual(self.world.requests[-1][2]["UNIT_RUN_DIR"], str(run_a))
        _ = self.recorded_dispatch(row, "completed", at=10)
        first = replace(first, row=replace(first.row, role=staff.KnownWorkerRole("impl")))
        run_b = self.root / "next-run"
        with patch.dict(os.environ, {"UNIT_RUN_DIR": str(run_b)}):
            _ = self.run_state()
            _ = staff.set_run(self.parent.id, staff.OpenRun(run_b))
            resumed = self.start(row.name)
            self.assertIsInstance(resumed, worker_panes.OpenWorker)
            assert isinstance(resumed, worker_panes.OpenWorker)
            self.assertEqual(resumed.row, first.row)
            self.assertEqual(resumed.terminal, first.terminal)
            self.assertEqual(len(self.world.launches), 2)
            self.assertEqual(self.world.launches, [herdr.ExistingPane(first.pane, first.terminal)] * 2)
            self.assertEqual(self.world.stops, [str(row.current_session)])
            self.assertEqual(self.world.closed, [])
            self.assertEqual(self.world.requests[-1][1][:2], ["resume", str(row.current_session)])
            self.assertEqual(self.world.requests[-1][2]["UNIT_RUN_DIR"], str(run_b))
            repeated = self.start(row.name)
            self.assertEqual(repeated, resumed)
            self.assertEqual(len(self.world.launches), 2)
            self.assertEqual(self.world.stops, [str(row.current_session)])

    def test_codex_launch_and_resume_keep_the_native_compaction_limit(self) -> None:
        first = self.start("reviewer", "review")
        self.assertIsInstance(first, worker_panes.OpenWorker)
        assert isinstance(first, worker_panes.OpenWorker)
        arguments = self.world.requests[-1][1]
        self.assertFalse(any(argument.startswith("notify=") for argument in arguments))
        self.assertFalse(any("model_auto_compact_token_limit" in argument for argument in arguments))
        self.assertIn(["-c", "notice.hide_rate_limit_model_nudge=true"],
                      [arguments[index:index + 2] for index in range(len(arguments) - 1)])
        config = self.root / "conf/direct.conf"
        write_text_atomic(config, config.read_text().replace("unit_compact_above_tokens=43000",
                                                             "unit_compact_above_tokens=67000"))
        self.world.end_agent(first.pane)
        resumed = self.start("reviewer", "review")
        self.assertIsInstance(resumed, worker_panes.OpenWorker)
        assert isinstance(resumed, worker_panes.OpenWorker)
        self.assertEqual(resumed.row, first.row)
        self.assertEqual(resumed.terminal, first.terminal)
        arguments = self.world.requests[-1][1]
        self.assertEqual(arguments[:2], ["resume", str(first.row.current_session)])
        self.assertFalse(any("model_auto_compact_token_limit" in argument for argument in arguments))
        self.assertIn(["-c", "notice.hide_rate_limit_model_nudge=true"],
                      [arguments[index:index + 2] for index in range(len(arguments) - 1)])
        self.assertFalse(any(argument.startswith("notify=") for argument in arguments))
        self.assertEqual(len(self.world.launches), 2)

    def test_worker_launch_uses_the_requested_pass_window(self) -> None:
        row = replace(self.worker("window-worker"), role=staff.KnownWorkerRole("impl"))
        _ = write_registry(self.root / "conf/models.conf", {
            'claude.agents': {'opus': 'high'},
            'compact_windows': {'worker.implement': '280000', 'worker.test': '320000'},
            'roles': {'worker': 'claude:opus:high'},
        }, base_text="[test_fixture]\n")
        policy = worker_panes.launch_policy("test", member=row)
        self.assertEqual(policy.compact_window, ("--autocompact", "320000"))

    def test_resume_uses_the_pane_folder_only_for_codex(self) -> None:
        for family in ("codex", "claude"):
            with self.subTest(family=family):
                _ = write_registry(self.root / "conf/models.conf", {
                    'roles': {'worker.implement': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:xhigh'},
                    'compact_windows': {'worker': '200k'},
                })
                first = self.start("folder-" + family)
                self.assertIsInstance(first, worker_panes.OpenWorker)
                assert isinstance(first, worker_panes.OpenWorker)
                self.assertNotIn("--cd", self.world.requests[-1][1])
                first_arguments = self.world.requests[-1][1]
                self.world.end_agent(first.pane)
                resumed = self.start(first.row.name)
                self.assertIsInstance(resumed, worker_panes.OpenWorker)
                assert isinstance(resumed, worker_panes.OpenWorker)
                self.assertEqual(resumed.row, first.row)
                self.assertEqual(resumed.terminal, first.terminal)
                arguments = self.world.requests[-1][1]
                if family == "codex":
                    self.assertEqual(arguments[:2], ["resume", str(first.row.current_session)])
                    for launch in (first_arguments, arguments):
                        self.assertEqual(launch.count("-C"), 1)
                        self.assertEqual(launch[launch.index("-C") + 1], str(self.root.resolve()))
                        self.assertEqual(sum(argument.startswith("projects=") for argument in launch), 1)
                    self.assertNotIn("--autocompact", first_arguments)
                    self.assertNotIn("--autocompact", arguments)
                else:
                    self.assertEqual(arguments[:2], ["--resume", str(first.row.current_session)])
                    self.assertNotIn("--cd", arguments)
                    for launch in (first_arguments, arguments):
                        self.assertEqual(launch.count("--autocompact"), 1)
                        self.assertEqual(launch[launch.index("--autocompact") + 1], "200k")

    def test_parked_launch_keeps_saved_settings_and_uses_the_worker_compact_window(self) -> None:
        _ = write_registry(self.root / "conf/models.conf", {'compact_windows': {'worker': '200k'}})
        for family in ("claude", "codex"):
            with self.subTest(family=family):
                row = self.worker(f"parked-{family}", family=family)
                parked_pass: dict[str, object] = {
                    "status": "active",
                    "parked_completion_id": "fixture-pass",
                    "delivery": {"completion_id": "fixture-pass"},
                    "parked_launch": {"thread": row.current_session, "family": family, "model": "saved-model",
                                      "effort": "medium", "sandbox": "read-only", "permission": "acceptEdits"},
                }
                policy = worker_panes.parked_launch_policy(row, parked_pass)
                assert isinstance(policy, worker_panes.LaunchPolicy)
                self.assertEqual(policy.settings, models_registry.LaunchSettings(family, "saved-model", "medium", ""))
                self.assertEqual((policy.sandbox, policy.permission), ("read-only", "acceptEdits"))
                expected_window = ("--autocompact", "200k") if family == "claude" else ()
                self.assertEqual(policy.compact_window, expected_window)

    def test_parked_claude_launch_uses_the_staff_window(self) -> None:
        row = self.worker("parked-claude", family="claude")
        registry = self.root / "conf/models.conf"
        _ = registry.write_text(f"""\
[roles]
worker=claude:opus:high

[compact_windows]
worker=200000
worker.{row.id}=320000
""")
        passed: dict[str, object] = {
            "status": "active",
            "parked_completion_id": "fixture-pass",
            "delivery": {"completion_id": "fixture-pass"},
            "parked_launch": {"thread": row.current_session, "family": "claude", "model": "saved-model",
                              "effort": "medium", "sandbox": "read-only", "permission": "acceptEdits"},
        }
        policy = worker_panes.parked_launch_policy(row, passed)
        assert isinstance(policy, worker_panes.LaunchPolicy)
        self.assertEqual(policy.compact_window, ("--autocompact", "320000"))

    def test_claude_launch_ignores_the_codex_compaction_limit(self) -> None:
        _ = write_registry(self.root / "conf/models.conf", {
            'roles': {'worker.implement': 'claude:opus:high, codex:gpt-test:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high'},
        })
        config = self.root / "conf/direct.conf"
        write_text_atomic(config, config.read_text().replace("unit_compact_above_tokens=43000",
                                                             "unit_compact_above_tokens=invalid"))
        self.assertIsInstance(self.start(), worker_panes.OpenWorker)
        family, arguments, _ = self.world.requests[-1]
        self.assertEqual(family, "claude")
        self.assertFalse(any("model_auto_compact_token_limit" in argument for argument in arguments))

        arguments = self.world.requests[-1][1]
        settings = arguments[arguments.index("--settings") + 1]
        hooks = cast(dict[str, dict[str, list[dict[str, list[dict[str, object]]]]]], json.loads(settings))
        command = hooks["hooks"]["Stop"][0]["hooks"][0]
        self.assertIn("turn_end.py", str(command["command"]))
        self.assertTrue(command["async"])

    def test_codex_launch_ignores_the_between_turn_compaction_limit(self) -> None:
        config = self.root / "conf/direct.conf"
        original = config.read_text()
        for index, value in enumerate(("", "invalid", "0", "-1", "1.5")):
            with self.subTest(value=value):
                write_text_atomic(config, original.replace("unit_compact_above_tokens=43000",
                                                           "unit_compact_above_tokens=" + value))
                result = self.start(f"compact-{index}")
                self.assertIsInstance(result, worker_panes.OpenWorker)
                family, arguments, _ = self.world.requests[-1]
                self.assertEqual(family, "codex")
                self.assertFalse(any("model_auto_compact_token_limit" in argument for argument in arguments))
                self.assertEqual(len(self.world.launches), index + 1)

    def test_same_role_keeps_a_worker_without_the_compaction_option(self) -> None:
        for family in ("codex", "claude"):
            with self.subTest(family=family):
                _ = write_registry(self.root / "conf/models.conf", {
                    'roles': {'worker.implement': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:xhigh'},
                })
                before = len(self.world.launches), self.world.stops.copy()
                name = "same-role-" + family
                result = self.start(name)
                assert isinstance(result, worker_panes.OpenWorker)
                self.dispatch(result.row, "impl")
                arguments = self.world.requests[-1][1]
                self.assertFalse(any("model_auto_compact_token_limit" in argument for argument in arguments))
                self.assertEqual(self.start(name), result)
                self.assertEqual((len(self.world.launches), self.world.stops), (before[0] + 1, before[1]))
                self.completed_dispatch(result.row, "impl")
                actual = self.world.foreground[result.pane][2]
                if family == "codex":
                    actual[actual.index("--sandbox") + 1] = "read-only"
                else:
                    index = actual.index("--settings")
                    del actual[index:index + 2]
                resumed = self.start(name)
                self.assertIsInstance(resumed, worker_panes.OpenWorker)
                assert isinstance(resumed, worker_panes.OpenWorker)
                self.assertEqual(resumed.row, result.row)
                self.assertEqual(resumed.terminal, result.terminal)
                self.assertEqual(len(self.world.launches), before[0] + 2)
                self.assertEqual(self.world.stops, [*before[1], str(result.row.current_session)])

    def test_role_change_resumes_a_worker_without_the_compaction_option(self) -> None:
        result = self.start()
        assert isinstance(result, worker_panes.OpenWorker)
        self.completed_dispatch(result.row, "impl")
        arguments = self.world.requests[-1][1]
        self.assertFalse(any("model_auto_compact_token_limit" in argument for argument in arguments))
        changed = self.start(role="review")
        self.assertIsInstance(changed, worker_panes.OpenWorker)
        assert isinstance(changed, worker_panes.OpenWorker)
        self.assertEqual(changed.row, replace(result.row, role=staff.KnownWorkerRole("review")))
        self.assertEqual(changed.terminal, result.terminal)
        arguments = self.world.requests[-1][1]
        self.assertFalse(any("model_auto_compact_token_limit" in argument for argument in arguments))
        self.assertEqual(arguments[arguments.index("--sandbox") + 1], "read-only")
        self.assertEqual(self.world.stops, [str(result.row.current_session)])
        self.assertEqual(len(self.world.launches), 2)

    def test_fresh_codex_publishes_the_first_turn_report_and_sends_no_second_turn(self) -> None:
        cases = (("current", "OpenWorker", "none", "yes"),
                 ("recap", "OpenWorker", "none", "yes"),
                 ("cached", "OpenWorker", "none", "yes"),
                 ("starting", "ClosedWorker", "starting", "no"),
                 ("stopped", "StoppedWorker", "none", "yes"),
                 ("missing", "ClosedWorker", "none", "no"))
        for mode, state_kind, scan_reason, parent_tab in cases:
            with self.subTest(mode=mode), ExitStack() as scope:
                name = "reviewer-" + mode
                reports: list[str] = []
                launch_count = len(self.world.launches)
                prompt_count = len(self.prompts())
                read = self.world.result
                run = self.world.run
                launch = self.world.launch
                native = self.world.native_process

                def published() -> bool:
                    return any(row.name == name for row in staff.snapshot().find(kind="worker", parent=self.parent.id))

                def reply(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
                    payload = read(*arguments, deadline=deadline)
                    pane_id = next((identity for identity, pane in self.world.locations.items()
                                    if pane.get("label") == "unit-" + name), "")
                    if arguments[:2] == ("pane", "list"):
                        panes = [dict(pane_reader.json_object(item, "fixture pane"))
                                 for item in pane_reader.json_items(payload["panes"], "fixture panes")]
                        for pane in panes:
                            if pane["pane_id"] == pane_id:
                                reports.append(pane_reader.pane_session(pane))
                                if mode == "starting" and published():
                                    for field in ("agent_session", "session_id"):
                                        if field in pane:
                                            del pane[field]
                        if published():
                            if mode == "starting":
                                panes = [pane for pane in panes if pane["pane_id"] != "w1:p0"]
                            elif mode == "missing":
                                panes = [pane for pane in panes if pane["pane_id"] != pane_id]
                        return {**payload, "panes": panes}
                    if (mode == "stopped" and published() and arguments[:2] == ("pane", "process-info")
                            and arguments[-1] == pane_id):
                        info = dict(pane_reader.json_object(payload["process_info"], "fixture processes"))
                        info.update(foreground_process_group_id=info["shell_pid"], foreground_processes=[])
                        return {**payload, "process_info": info}
                    return payload

                def result(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
                    if mode == "cached" and arguments[:2] == ("pane", "list"):
                        return super(PaneWorld, self.world).result(*arguments, deadline=deadline)
                    return reply(*arguments, deadline=deadline)

                def transport(*arguments: str, deadline: float = math.inf) -> str:
                    if mode == "cached" and arguments[:2] == ("pane", "list"):
                        return json.dumps({"result": reply(*arguments, deadline=deadline)})
                    return run(*arguments, deadline=deadline)

                def started(session: str, destination: herdr.NewTab | herdr.SplitPane | herdr.ExistingPane,
                            prepared: herdr.PreparedAgentEnvironment, kind: str, arguments: list[str],
                            opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt, timeout_ms: int, *, agent: str,
                            reported_unknown: str = "",
                            agent_name: str | herdr.AgentNameSource = herdr.AgentNameSource.MEMBER_REFERENCE,
                            configured: LaunchConfiguration = member_launch.LAUNCH_WITHOUT_STAFF) -> herdr.AgentLaunched:
                    launched = launch(session, destination, prepared, kind, arguments, opening, timeout_ms,
                                      agent=agent, reported_unknown=reported_unknown, agent_name=agent_name,
                                      configured=configured)
                    if mode == "recap":
                        self.world.screens[launched.pane] = (
                            CODEX_RECAP + "\n\n\n› Ask Codex to do anything\n\n  unassigned | ~/rust/project")
                    if mode == "cached":
                        _ = scope.enter_context(herdr.observation_snapshot())
                    return launched

                def process(pid: int, kind: str, reported: str = "") -> pane_reader.NativeAgentProcess:
                    observed = self.world.processes[pid]
                    if kind == "codex" and observed.environment.get("UNIT_TEAM_ROLE") == name and not reported:
                        raise pane_reader.CodexPaneStarting(pane_reader.StartingCodexPane(pid))
                    return native(pid, kind, reported)

                _ = scope.enter_context(patch.object(self.world, "result", side_effect=result))
                _ = scope.enter_context(patch.object(self.world, "run", side_effect=transport))
                _ = scope.enter_context(patch.object(herdr, "launch_prepared_agent", side_effect=started))
                _ = scope.enter_context(patch.object(pane_reader, "native_process", side_effect=process))
                start = herdr._ForegroundStart(1, 0)  # pyright: ignore[reportPrivateUsage]
                _ = scope.enter_context(patch.object(herdr, "_foreground_start", return_value=start))
                _ = scope.enter_context(patch.object(time, "monotonic", return_value=100.0))
                _ = scope.enter_context(patch.object(time, "sleep", side_effect=AssertionError("worker start must not sleep")))
                _ = scope.enter_context(patch.object(Event, "wait", side_effect=AssertionError("worker start must not wait")))
                with redirect_stderr(io.StringIO()) as notes:
                    first = self.start(name, "review")
                self.assertEqual(len(self.world.launches), launch_count + 1)
                prompts = self.prompts()
                self.assertEqual(len(prompts), prompt_count + 1)
                self.assertIn("Reply with ready. Do not use tools.", prompts[-1][-1])
                self.assertIn("--no-daemon", self.world.requests[-1][1])
                self.assertEqual(self.world.closed, [])
                if state_kind != "OpenWorker":
                    self.assertIsInstance(first, worker_panes.UncertainWorker)
                    assert isinstance(first, worker_panes.UncertainWorker)
                    self.assertIn("agent launch is incomplete", first.reason)
                    self.assertIn("state=" + state_kind, first.reason)
                    self.assertIn("scan=" + scan_reason, first.reason)
                    self.assertIn("parent_tab=" + parent_tab, first.reason)
                    self.assertEqual(len(first.reason.splitlines()), 1)
                    self.assertIn(first.reason, notes.getvalue())
                    self.assertEqual(staff.by_id(first.row.id), first.row)
                    continue
                self.assertIsInstance(first, worker_panes.OpenWorker)
                assert isinstance(first, worker_panes.OpenWorker)
                report = cast(dict[str, str], self.world.locations[first.pane]["agent_session"])
                self.assertEqual(first.row.current_session, report["value"])
                if mode == "cached":
                    self.assertIn("", reports)
                    self.assertEqual(reports[-1], first.row.current_session)
                before = self.staff_state()
                again = self.start(name, "review")
                self.assertEqual(again, first)
                self.assertEqual(self.staff_state(), before)
                self.assertEqual(self.prompts(), prompts)
                self.assertEqual(len(self.world.launches), launch_count + 1)

    def test_codex_start_interrupted_before_the_first_turn_reuses_the_same_terminal(self) -> None:
        self.world.interrupt = "agent"
        _ = self.start("reviewer", "review")
        terminal = self.world.locations["w1:p1"]["terminal_id"]
        result = self.start("reviewer", "review")
        self.assertIsInstance(result, worker_panes.OpenWorker)
        assert isinstance(result, worker_panes.OpenWorker)
        self.assertEqual((result.pane, result.terminal), ("w1:p1", terminal))
        self.assertEqual(len(self.world.launches), 1)
        self.assertEqual(len(self.prompts()), 1)
        self.assertTrue(self.world.stop(result.row, self.world))
        self.assertEqual(self.observation(result.row),
                         worker_panes.StoppedWorker(result.row, result.pane, result.terminal))
        entry = pane_launch.read_entries(pane_launch.record_directory() / "agents.json")[result.pane]
        self.assertEqual(cast(dict[str, object], entry)["staff_id"], result.row.id)
        self.assertNotIn("config_dir", cast(dict[str, object], entry))

        with self.subTest(executable="node"):
            self.world.interrupt = "agent"
            _ = self.start("node-reviewer", "review")
            pid, family, arguments = self.world.foreground["w1:p2"]
            self.world.foreground["w1:p2"] = pid, family, ["node", "/opt/@openai/codex/bin/codex.js", *arguments[1:]]
            with patch.object(pane_launch, "launch", wraps=pane_launch.launch) as launch:
                recovered = self.start("node-reviewer", "review")
            self.assertIsInstance(recovered, worker_panes.OpenWorker)
            assert isinstance(recovered, worker_panes.OpenWorker)
            self.assertEqual([record.args[4] for record in launch.call_args_list], [["codex", *arguments[1:]]])
            self.assertEqual(recovered.pane, "w1:p2")
            self.assertTrue(self.world.stop(recovered.row, self.world))
            self.assertEqual(self.observation(recovered.row),
                             worker_panes.StoppedWorker(recovered.row, recovered.pane, recovered.terminal))

    def test_failed_publication_closes_the_pane_before_a_new_first_turn(self) -> None:
        with patch.object(staff, "ensure_worker", side_effect=staff.StaffRefused("publication interrupted")):
            result = self.start("reviewer", "review")
        self.assertIsInstance(result, worker_panes.UnpublishedWorker)
        assert isinstance(result, worker_panes.UnpublishedWorker)
        failed_pane = result.pane
        prompts = self.prompts()
        self.assertEqual(self.world.closed, [(failed_pane, "terminal-" + failed_pane)])
        result = self.start("reviewer", "review")
        self.assertIsInstance(result, worker_panes.OpenWorker)
        assert isinstance(result, worker_panes.OpenWorker)
        self.assertNotEqual(result.pane, failed_pane)
        self.assertEqual(self.prompts()[:len(prompts)], prompts)
        self.assertEqual(len(self.prompts()), len(prompts) + 1)
        self.assertEqual(len(self.world.launches), 2)

    def test_codex_recap_without_an_input_line_blocks_the_first_turn(self) -> None:
        self.world.screens["w1:p1"] = CODEX_RECAP
        path = self.root / "conf/direct.conf"
        write_text_atomic(path, path.read_text().replace("worker_first_turn_seconds=120", "worker_first_turn_seconds=1"))
        elapsed = 0.0

        def advance(seconds: float) -> None:
            nonlocal elapsed
            elapsed += seconds

        with (patch.object(time, "monotonic", side_effect=lambda: elapsed),
              patch.object(time, "sleep", side_effect=advance)):
            result = self.start("reviewer", "review")
        self.assertEqual(self.prompts(), [])
        self.assertIsInstance(result, worker_panes.UnpublishedWorker)
        assert isinstance(result, worker_panes.UnpublishedWorker)
        self.assertIn(CODEX_RECAP, result.cause)
        self.assertIn(f"{self.world.binary} --session agents pane list", result.cause)

    def test_first_turn_timeout_closes_the_unpublished_codex_pane(self) -> None:
        self.world.first_turn_timeout = True
        result = self.start("reviewer", "review")
        self.assertIsInstance(result, worker_panes.UnpublishedWorker)
        assert isinstance(result, worker_panes.UnpublishedWorker)
        self.assertIn("timed out", result.cause)
        self.assertEqual(staff.snapshot().find(kind="worker", parent=self.parent.id), [])
        self.assertEqual(set(self.world.locations), {"w1:p0"})
        self.assertEqual(self.world.closed, [(result.pane, "terminal-" + result.pane)])

    def test_first_turn_reads_its_text_and_wait_limit_from_configuration(self) -> None:
        path = self.root / "conf/direct.conf"
        write_text_atomic(path, path.read_text().replace("Reply with ready. Do not use tools.", "Reply with configured-ready.")
                          .replace("worker_first_turn_seconds=120", "worker_first_turn_seconds=45"))
        with patch.object(time, "monotonic", return_value=100.0):
            result = self.start("reviewer", "review")
        self.assertIsInstance(result, worker_panes.OpenWorker)
        prompt = self.prompts()[0]
        self.assertIn("Reply with configured-ready.", prompt[-1])
        wait = next(command for command in self.world.commands if command[:2] == ("agent", "wait"))
        self.assertEqual(wait[-6:], ("--until", "done", "--until", "idle", "--timeout", "45000"))

    def test_first_turn_that_ends_at_idle_returns_the_session(self) -> None:
        self.world.turn_end_status = herdr.AgentStatus.IDLE
        result = self.start("reviewer", "review")
        self.assertIsInstance(result, worker_panes.OpenWorker)
        assert isinstance(result, worker_panes.OpenWorker)
        self.assertEqual(result.status, herdr.AgentStatus.IDLE)
        self.assertEqual(result.row.current_session,
                         cast(dict[str, str], self.world.locations[result.pane]["agent_session"])["value"])

    def test_first_turn_wait_starts_after_the_session_report_is_available(self) -> None:
        for pending_reads in (1, 2):
            with self.subTest(pending_reads=pending_reads):
                self.world.report_reads_before_publish = pending_reads
                before = len(self.world.report_reads_at_wait)
                prompt_count = len(self.prompts())
                elapsed = 0.0

                def advance(seconds: float) -> bool:
                    nonlocal elapsed
                    self.assertGreater(seconds, 0)
                    self.assertLessEqual(seconds, 0.1)
                    elapsed += seconds
                    return False

                with (patch.object(time, "monotonic", side_effect=lambda: elapsed),
                      patch.object(Event, "wait", side_effect=advance)):
                    result = self.start(f"reviewer-{pending_reads}", "review")
                self.assertIsInstance(result, worker_panes.OpenWorker)
                assert isinstance(result, worker_panes.OpenWorker)
                self.assertEqual(result.row.current_session,
                                 cast(dict[str, str], self.world.locations[result.pane]["agent_session"])["value"])
                self.assertEqual(self.world.report_reads_at_wait[before:], [0])
                self.assertEqual(len(self.prompts()), prompt_count + 1)

    def test_configured_launch_timeout_applies_to_fresh_start_and_resume(self) -> None:
        path = self.root / "conf/direct.conf"
        write_text_atomic(path, path.read_text().replace("pane_agent_start_seconds=90", "pane_agent_start_seconds=37"))
        opened = self.start("reviewer", "review")
        self.assertIsInstance(opened, worker_panes.OpenWorker)
        assert isinstance(opened, worker_panes.OpenWorker)
        self.assertTrue(self.world.stop(opened.row, self.world))
        write_text_atomic(path, path.read_text().replace("pane_agent_start_seconds=37", "pane_agent_start_seconds=61"))
        resumed = self.start("reviewer", "review")
        self.assertIsInstance(resumed, worker_panes.OpenWorker)
        self.assertEqual(self.world.launch_timeouts, [37000, 61000])

    def test_unusable_launch_timeout_refuses_start_without_a_split(self) -> None:
        path = self.root / "conf/direct.conf"
        write_text_atomic(path, path.read_text().replace("pane_agent_start_seconds=90", "pane_agent_start_seconds=invalid"))
        result = self.start()
        self.assertIsInstance(result, worker_panes.StartRefused)
        assert isinstance(result, worker_panes.StartRefused)
        self.assertEqual(result.reason, worker_panes.StartRefusal.INVALID_ROLE_CONFIGURATION)
        self.assertEqual(self.world.launches, [])

    def test_codex_resume_in_a_new_pane_without_a_report_needs_no_first_turn(self) -> None:
        row = self.worker("reviewer", family="codex")

        def resumed_process(pid: int, kind: str, reported: str = "") -> pane_reader.NativeAgentProcess:
            process = self.world.native_process(pid, kind, reported)
            if kind == "codex" and process.identity.id == row.current_session:
                return pane_reader.NativeAgentProcess(pane_reader.LaunchArgument(row.current_session), process.started, process.environment)
            return process

        with (patch.object(pane_reader, "native_process", side_effect=resumed_process),
              patch.object(time, "sleep", side_effect=AssertionError("resume must not wait for a report")),
              patch.object(Event, "wait", side_effect=AssertionError("resume must not wait for a report"))):
            opened = self.start("reviewer", "review")
        self.assertIsInstance(opened, worker_panes.OpenWorker)
        assert isinstance(opened, worker_panes.OpenWorker)
        self.assertEqual(opened.row, replace(row, role=staff.KnownWorkerRole("review")))
        self.assertEqual(staff.by_id(row.id), opened.row)
        self.assertEqual(self.world.launches, [herdr.SplitPane("w1:p0", "right", 0.667, "unit-reviewer")])
        self.assertEqual(self.prompts(), [])
        self.assertEqual(self.world.requests[0][1][:3], ["resume", row.current_session, "--no-daemon"])

    def test_fresh_codex_not_ready_closes_the_pane_without_a_first_turn(self) -> None:
        self.world.outcome = herdr.PromptNotSubmitted("agent_not_ready")
        result = self.start("reviewer", "review")
        self.assertIsInstance(result, worker_panes.UnpublishedWorker)
        assert isinstance(result, worker_panes.UnpublishedWorker)
        self.assertEqual(result.cause, "agent_not_ready")
        self.assertEqual(self.prompts(), [])
        self.assertEqual(staff.snapshot().find(kind="worker", parent=self.parent.id), [])
        self.assertEqual(set(self.world.locations), {"w1:p0"})

    def test_report_after_done_publishes_before_the_first_turn_deadline(self) -> None:
        self.world.report_reads_before_publish = 2
        result = self.start("reviewer", "review")
        self.assertIsInstance(result, worker_panes.OpenWorker)
        assert isinstance(result, worker_panes.OpenWorker)
        self.assertEqual(result.row.current_session,
                         cast(dict[str, str], self.world.locations[result.pane]["agent_session"])["value"])
        self.assertEqual(len(self.prompts()), 1)

    def test_missing_report_at_the_first_turn_deadline_closes_the_unpublished_pane(self) -> None:
        path = self.root / "conf/direct.conf"
        write_text_atomic(path, path.read_text().replace("worker_first_turn_seconds=120", "worker_first_turn_seconds=1"))
        self.world.report_reads_before_publish = 1000000
        result = self.start("reviewer", "review")
        self.assertIsInstance(result, worker_panes.UnpublishedWorker)
        assert isinstance(result, worker_panes.UnpublishedWorker)
        self.assertEqual(result.cleanup, worker_panes.UnpublishedCleanup.PANE_CLOSED)
        self.assertEqual(staff.snapshot().find(kind="worker", parent=self.parent.id), [])
        self.assertEqual(set(self.world.locations), {"w1:p0"})

    def test_unreadable_activity_during_recovery_returns_unknown_without_input(self) -> None:
        self.world.interrupt = "agent"
        _ = self.start("reviewer", "review")
        self.world.unknown["w1:p1"] = "activity is unreadable"
        result = self.start("reviewer", "review")
        self.assertIsInstance(result, worker_panes.ProcessUnknownWorker)
        assert isinstance(result, worker_panes.ProcessUnknownWorker)
        self.assertEqual(result.pane, "w1:p1")
        self.assertIn("activity is unreadable", result.reason)
        self.assertEqual(self.prompts(), [])

    def test_fresh_codex_pane_missing_before_the_first_turn_stays_unpublished(self) -> None:
        self.world.disappear_after_launch = True
        result = self.start("reviewer", "review")
        self.assertIsInstance(result, worker_panes.UnpublishedWorker)
        assert isinstance(result, worker_panes.UnpublishedWorker)
        self.assertIn("launched terminal is missing", result.cause)
        self.assertEqual(self.prompts(), [])
        self.assertEqual(staff.snapshot().find(kind="worker", parent=self.parent.id), [])

    def test_refused_new_worker_closes_only_the_pane_it_started(self) -> None:
        with patch.object(staff, "ensure_worker", side_effect=staff.StaffRefused("TEST admission refused")):
            result = self.start("TEST-refused")
        self.assertIsInstance(result, worker_panes.UnpublishedWorker)
        assert isinstance(result, worker_panes.UnpublishedWorker)
        self.assertEqual(self.world.closed, [(result.pane, "terminal-" + result.pane)])
        self.assertEqual(set(self.world.locations), {"w1:p0"})
        self.assertEqual(set(self.world.foreground), {"w1:p0"})
        self.assertEqual(staff.snapshot().find(kind="worker", parent=self.parent.id), [])

    def test_new_worker_without_a_submitted_prompt_closes_its_pane(self) -> None:
        self.world.outcome = herdr.PromptNotSubmitted("TEST prompt not submitted")
        result = self.start("TEST-no-prompt")
        self.assertIsInstance(result, worker_panes.UnpublishedWorker)
        assert isinstance(result, worker_panes.UnpublishedWorker)
        self.assertEqual(self.world.closed, [(result.pane, "terminal-" + result.pane)])
        self.assertEqual(set(self.world.locations), {"w1:p0"})
        self.assertEqual(set(self.world.foreground), {"w1:p0"})

    def test_failed_admission_keeps_a_replacement_process(self) -> None:
        for existing in (False, True):
            with self.subTest(existing=existing):
                name = "replacement-" + str(existing)
                if existing:
                    identity = staff.native_id(fixture_runtime_id(name))
                    row = staff.StaffRow(identity, "worker", name, staff.ReportsTo(self.parent.id), current_session=identity)
                    self.world.add(row, "w1:p9", live=False, label=worker_panes.agent_name(self.parent, name))
                replacements: list[str] = []

                def refuse(*args: object, **kwargs: object) -> None:
                    del args, kwargs
                    pane = max(self.world.foreground, key=lambda key: self.world.foreground[key][0])
                    self.world.activate(fixture_runtime_id(name + "-new"), pane, "codex")
                    pid = self.world.foreground[pane][0]
                    write_text_atomic(self.world.process_root / str(pid) / "stat", f"{pid} (fixture) S " + "0 " * 18 + "2\n")
                    replacements.append(pane)
                    raise staff.StaffRefused("publication interrupted")

                closed, signals = self.world.closed.copy(), self.world.signals.copy()
                with (patch.object(staff, "ensure_worker", side_effect=refuse),
                      redirect_stderr(io.StringIO()) as errors):
                    result = self.start(name)
                self.assertIsInstance(result, worker_panes.UnpublishedWorker)
                assert isinstance(result, worker_panes.UnpublishedWorker)
                self.assertEqual(replacements, [result.pane])
                self.assertIn(result.pane, self.world.foreground)
                self.assertEqual((self.world.closed, self.world.signals), (closed, signals))
                self.assertEqual(len(errors.getvalue().splitlines()), 1, errors.getvalue())
                self.assertIn(result.pane, errors.getvalue())
                self.assertIn("launched agent process changed", errors.getvalue())

    def test_damaged_detached_record_prevents_idle_proof(self) -> None:
        row = self.worker()
        self.world.add(row, "w1:p1", live=False)
        stopped = self.observation(row)
        assert isinstance(stopped, worker_panes.StoppedWorker)
        run = self.root / "run"
        path = run / "detached_runs/000-damaged.json"
        write_text_atomic(path, "{")
        with self.assertRaises(worker_lifecycle.WorkerStateUnreadable) as raised:
            _ = worker_panes.can_close(stopped, run=worker_panes.DispatchRun(run))
        self.assertEqual(raised.exception.path, path)

    def test_active_submission_holds_the_worker_after_the_launcher_returns(self) -> None:
        opened = self.start()
        assert isinstance(opened, worker_panes.OpenWorker)
        self.dispatch(opened.row, "impl")
        run = self.root / "run"
        progress_history.save_dispatch_delivery(run, "dispatch-" + opened.row.name,
            pass_recorder.DispatchDelivery("saved prompt", "dispatch-" + opened.row.name, str(self.root / "reply"), "",
                                              progress_history.NO_COMPLETION_ACTIONS))
        with patch("scripts.agents.detached_runs.live_runs", return_value=[]):
            self.assertIsInstance(worker_panes.can_close(opened), worker_panes.Kept)
            self.assertIsInstance(self.start(role="review"), worker_panes.StartRefused)

            path = run / unit_runs.STATE_FILE
            state = cast(dict[str, object], json.loads(path.read_text()))
            passes = cast(dict[str, dict[str, object]], state["pass"])
            passes["newer-slot"] = {"worker_id": opened.row.id, "instance_id": "newer-pass",
                                    "started_at": 1, "status": "completed"}
            write_text_atomic(path, json.dumps(state))
            self.reply_to_dispatch(opened.row, "newer-pass")
            self.assertIsInstance(worker_panes.can_close(opened), worker_panes.CloseAllowed)
            self.assertIsInstance(self.start(role="review"), worker_panes.OpenWorker)

    def test_failed_unpublished_close_reports_one_anomaly(self) -> None:
        for failure in (False, OSError("TEST close failed\nsecond line")):
            with self.subTest(failure=failure):
                with (patch.object(staff, "ensure_worker", side_effect=staff.StaffRefused("TEST admission refused")),
                      patch.object(self.world, "close_pane", side_effect=failure if isinstance(failure, OSError) else None,
                                   return_value=False), redirect_stderr(io.StringIO()) as errors):
                    result = self.start("TEST-close-" + str(isinstance(failure, OSError)))
                self.assertIsInstance(result, worker_panes.UnpublishedWorker)
                assert isinstance(result, worker_panes.UnpublishedWorker)
                self.assertEqual(len(errors.getvalue().splitlines()), 1, errors.getvalue())
                self.assertIn("anomaly:", errors.getvalue())
                self.assertIn(result.pane, errors.getvalue())
                self.assertIn(result.pane, self.world.locations)

    def test_failed_recovery_admission_keeps_the_pane_this_call_did_not_start(self) -> None:
        self.world.interrupt = "agent"
        _ = self.start("TEST-recovery")
        with patch.object(staff, "ensure_worker", side_effect=staff.StaffRefused("TEST admission refused")):
            result = self.start("TEST-recovery")
        self.assertIsInstance(result, worker_panes.UnpublishedWorker)
        assert isinstance(result, worker_panes.UnpublishedWorker)
        self.assertIn(result.pane, self.world.locations)
        self.assertIn(result.pane, self.world.foreground)
        self.assertEqual(self.world.closed, [])
        self.assertEqual(len(self.world.launches), 1)

    def test_failed_admission_quits_the_agent_started_in_an_existing_pane(self) -> None:
        identity = staff.native_id(fixture_runtime_id("TEST-existing-shell"))
        row = staff.StaffRow(identity, "worker", "TEST-existing", staff.ReportsTo(self.parent.id), current_session=identity)
        self.world.add(row, "w1:p1", live=False, label=worker_panes.agent_name(self.parent, row.name))
        with patch.object(staff, "ensure_worker", side_effect=staff.StaffRefused("TEST admission refused")):
            result = self.start(row.name)
        self.assertIsInstance(result, worker_panes.UnpublishedWorker)
        self.assertIn("w1:p1", self.world.locations)
        self.assertNotIn("w1:p1", self.world.foreground)
        self.assertEqual(self.world.closed, [])
        self.assertIsInstance(self.world.pane_activity("w1:p1"), herdr.PaneAtShell)

    def test_idle_workers_without_delivered_dispatches_can_close(self) -> None:
        for index, status in enumerate(("", "error", "refused"), start=1):
            with self.subTest(status=status):
                row = self.worker("TEST-failed-" + str(index))
                pane = "w1:p" + str(index)
                self.world.add(row, pane)
                if status:
                    self.dispatch(row, "impl")
                    path = self.root / "run/progress_history_state.json"
                    state = cast(dict[str, object], json.loads(path.read_text()))
                    passed = cast(dict[str, dict[str, object]], state["pass"])
                    passed[row.name]["status"] = status
                    write_text_atomic(path, json.dumps(state))
                result = worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name))
                self.assertIsInstance(result, worker_panes.Closed)
                self.assertNotIn(pane, self.world.locations)
                self.assertNotIn(pane, self.world.foreground)

        for status in (herdr.AgentStatus.IDLE, herdr.AgentStatus.WORKING):
            with self.subTest(status=status, cause="input after the final reply"):
                row = self.worker("no-pass-" + status.value)
                pane = "w1:no-pass-" + status.value
                self.world.add(row, pane)
                observed = self.observation(row)
                assert isinstance(observed, worker_panes.OpenWorker)
                observed = replace(observed, status=status)
                self.assertIsInstance(worker_panes.can_close(observed), worker_panes.CloseAllowed)
                backend = staff.backend(row)
                assert isinstance(backend, (staff.ClaudeBackend, staff.CodexBackend))
                source = worker_admission.transcript_source(row, backend)
                with source.open("a") as stream:
                    _ = stream.write(json.dumps({"type": "user", "message": {
                        "role": "user", "content": "The next task needs a reply."}}) + "\n")
                self.assertEqual(worker_panes.can_close(observed),
                                 worker_panes.Kept("last turn does not end with an assistant reply"))
                source.unlink()
                self.assertIsInstance(worker_panes.can_close(observed), worker_panes.Kept)
                self.assertIn(pane, self.world.locations)

    def test_stale_active_pass_allows_close_without_rewriting_the_pass(self) -> None:
        opened = self.start()
        assert isinstance(opened, worker_panes.OpenWorker)
        self.dispatch(opened.row, "impl")
        path = self.root / "run/progress_history_state.json"
        command = ["bash", "/fixture/assign.sh", "impl", "prompt with spaces", "--to", opened.row.name]
        state = cast(dict[str, object], json.loads(path.read_text()))
        passed = cast(dict[str, dict[str, object]], state["pass"])[opened.row.name]
        passed["launcher_command"] = command
        for pid, arguments, held in ((4321, ["python", "/fixture/assign.py", *command[2:]], True),
                                     (4321, [], False),
                                     (4321, ["python", "/fixture/other.py", *command[2:]], False),
                                     (4321, ["python", "/fixture/assign.py", "review", *command[3:]], False),
                                     (0, [], False)):
            with self.subTest(pid=pid, arguments=arguments):
                passed["launcher_pid"] = pid
                write_text_atomic(path, json.dumps(state))
                before = path.read_bytes()
                with patch.object(detached_run_process, "process_args", return_value=arguments):
                    result = worker_panes.worker_dispatch_state(opened.row, self.root / "run")
                    if held:
                        self.assertEqual(result, worker_panes.DispatchHoldsWorker("launcher is live"))
                        self.assertEqual(worker_panes.can_close(opened), worker_panes.Kept("launcher is live"))
                    else:
                        self.assertEqual(result, worker_panes.ReleasedWorkerPass.STALE_ACTIVE)
                        self.assertIsInstance(worker_panes.can_close(opened), worker_panes.CloseAllowed)
                self.assertEqual(path.read_bytes(), before)
        self.assertIsInstance(worker_panes.close(self.parent.id, staff.WorkerName.parse(opened.row.name)), worker_panes.Closed)
        self.assertEqual(path.read_bytes(), before)

    def test_stale_active_pass_allows_a_role_change_without_rewriting_the_pass(self) -> None:
        opened = self.start()
        assert isinstance(opened, worker_panes.OpenWorker)
        self.dispatch(opened.row, "impl")
        path = self.root / "run/progress_history_state.json"
        before = path.read_bytes()
        changed = self.start(role="review")
        self.assertIsInstance(changed, worker_panes.OpenWorker)
        self.assertEqual(len(self.world.launches), 2)
        self.assertEqual(path.read_bytes(), before)

    def test_role_only_history_does_not_hold_the_worker(self) -> None:
        opened = self.start()
        assert isinstance(opened, worker_panes.OpenWorker)
        missing = progress_history.DispatchDetailNotRecorded.UNRECORDED
        history = progress_history.RecordedDispatch("impl", missing, missing, missing)
        with patch.object(progress_history, "last_dispatch", return_value=history):
            self.assertIsInstance(worker_panes.can_close(opened), worker_panes.CloseAllowed)
            self.assertIsInstance(self.start(role="review"), worker_panes.OpenWorker)

    def test_stale_active_pass_allows_a_stopped_pane_to_close(self) -> None:
        row = self.worker()
        self.world.add(row, "w1:p1", live=False)
        self.dispatch(row, "impl")
        observed = self.observation(row)
        assert isinstance(observed, worker_panes.StoppedWorker)
        self.assertIsInstance(worker_panes.can_close(observed), worker_panes.CloseAllowed)
        self.assertIsInstance(worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name)), worker_panes.Closed)

    def test_launcher_can_close_its_own_completed_turn_while_it_holds_the_lock(self) -> None:
        opened = self.start()
        assert isinstance(opened, worker_panes.OpenWorker)
        self.dispatch(opened.row, "impl")
        self.reply_to_dispatch(opened.row, "dispatch-" + opened.row.name)
        name = staff.WorkerName.parse(opened.row.name)
        with worker_panes.worker_lock(self.parent.id, name) as hold:
            assert isinstance(hold, worker_panes.WorkerLockHold)
            self.assertIsInstance(worker_panes.can_close(opened, lock=hold), worker_panes.CloseAllowed)
            self.assertIsInstance(worker_panes.close(self.parent.id, name, lock=hold), worker_panes.Closed)

    def test_active_pass_with_a_live_launcher_blocks_role_change(self) -> None:
        opened = self.start()
        assert isinstance(opened, worker_panes.OpenWorker)
        self.dispatch(opened.row, "impl")
        path = staff.record_path().parent / "locks" / f"{opened.row.id}.lock"
        write_text_atomic(path, "")
        script = "import fcntl,sys; f=open(sys.argv[1]); fcntl.flock(f,fcntl.LOCK_EX); print('held',flush=True); sys.stdin.read()"
        with subprocess.Popen([sys.executable, "-c", script, str(path)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as launcher:
            assert launcher.stdout is not None
            self.assertEqual(launcher.stdout.readline(), "held\n")
            try:
                self.assertIsInstance(worker_panes.can_close(opened), worker_panes.Kept)
                changed = self.start(role="review")
                self.assertIsInstance(changed, worker_panes.StartRefused)
                assert isinstance(changed, worker_panes.StartRefused)
                self.assertEqual(changed.reason, worker_panes.StartRefusal.BUSY_ROLE_CHANGE)
                self.assertEqual((len(self.world.launches), self.world.stops), (1, []))
            finally:
                _ = launcher.communicate("release")

    def test_detached_run_fixture_publishes_after_supervisor_readiness(self) -> None:
        row = self.worker()
        run = self.root / "run"
        path = run / "detached_runs" / (row.name + ".json")
        readiness = io.StringIO()
        supervisor = MagicMock(spec=subprocess.Popen)
        supervisor.pid = 123
        supervisor.stdout = readiness

        def release_readiness(readers: list[io.StringIO], _writers: list[io.StringIO], _errors: list[io.StringIO],
                              _timeout: float) -> tuple[list[io.StringIO], list[io.StringIO], list[io.StringIO]]:
            self.assertFalse(path.exists(), "The fixture published the record before readiness.")
            _ = readiness.write("ready\n")
            _ = readiness.seek(0)
            return readers, [], []

        with (patch.object(subprocess, "Popen", return_value=nullcontext(supervisor)),
              patch.object(select, "select", side_effect=release_readiness) as read_ready,
              live_detached_run(run, row)):
            read_ready.assert_called_once()
            self.assertTrue(path.is_file())

    def test_close_keeps_a_worker_with_a_live_detached_run(self) -> None:
        for live in (True, False):
            with self.subTest(live=live):
                row = self.worker("live" if live else "stopped")
                pane = "w1:p-" + row.name
                self.world.add(row, pane, live=live)
                self.completed_dispatch(row, "impl")
                observed = self.observation(row)
                assert isinstance(observed, (worker_panes.OpenWorker, worker_panes.StoppedWorker))
                with live_detached_run(self.root / "run", row):
                    self.assertEqual(worker_panes.can_close(observed), worker_panes.Kept("a detached run is live"))
                    self.assertEqual(worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name)),
                                     worker_panes.Kept("a detached run is live"))
                self.assertEqual(self.world.closed, [])
                self.assertIn(pane, self.world.locations)

    def test_the_stop_close_closes_only_a_dead_worker_pane_that_waits_only_for_its_done(self) -> None:
        awaiting = worker_panes.DispatchHoldsWorker(worker_panes.CompletionRecovery.WAITING_ON_REPLY)
        dead = worker_panes.CloseEndedPane.STOPPED_AWAITING_DONE
        cases: tuple[tuple[bool, worker_panes.DispatchHoldsWorker, worker_panes.CloseEndedPane, bool], ...] = (
            (False, awaiting, dead, True),
            (False, awaiting, worker_panes.CloseEndedPane.CHECK, False),
            (True, awaiting, dead, False),
            (False, worker_panes.DispatchHoldsWorker("a detached run is live"), dead, False),
        )
        for index, (live, hold, park, closes) in enumerate(cases):
            with self.subTest(live=live, hold=hold.blocker, park=park.name):
                row = self.worker(f"dead{index}")
                pane = "w1:p-" + row.name
                self.world.add(row, pane, live=live)
                observed = self.observation(row)
                assert isinstance(observed, (worker_panes.OpenWorker, worker_panes.StoppedWorker))
                with patch.object(worker_panes, "worker_dispatch_state", return_value=hold):
                    allowed = worker_panes.can_close(observed, park=park)
                    closed = worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name), park=park)
                if closes:
                    self.assertIsInstance(allowed, worker_panes.CloseAllowed)
                    self.assertEqual(closed, worker_panes.Closed())
                    self.assertNotIn(pane, self.world.locations)
                else:
                    self.assertEqual(allowed, worker_panes.Kept(hold.reason))
                    self.assertEqual(closed, worker_panes.Kept(hold.reason))
                    self.assertIn(pane, self.world.locations)

    def test_an_ended_process_closes_its_pane_with_open_work_but_not_with_a_live_detached_run(self) -> None:
        ended = worker_panes.CloseEndedPane.PROCESS_ENDED
        open_work = worker_panes.DispatchHoldsWorker("submitted pass awaits completion")
        cases: tuple[tuple[bool, worker_panes.DispatchHoldsWorker, bool], ...] = (
            (False, open_work, True),
            (True, open_work, False),
            (False, worker_panes.DispatchHoldsWorker("a detached run is live"), False),
        )
        for index, (live, hold, closes) in enumerate(cases):
            with self.subTest(live=live, hold=hold.blocker):
                row = self.worker(f"ended{index}")
                name = staff.WorkerName.parse(row.name)
                pane = "w1:p-" + row.name
                self.world.add(row, pane, live=live)
                observed = self.observation(row)
                assert isinstance(observed, (worker_panes.OpenWorker, worker_panes.StoppedWorker))
                with patch.object(worker_panes, "worker_dispatch_state", return_value=hold):
                    self.assertEqual(worker_panes.can_close(observed, park=ended),
                                     worker_panes.Kept(hold.reason) if live else
                                     worker_panes.Kept("the worker lock is unavailable for an ended process"))
                with (worker_panes.worker_lock(self.parent.id, name, blocking=True) as lock,
                      patch.object(worker_panes, "worker_dispatch_state", return_value=hold)):
                    assert isinstance(lock, worker_panes.WorkerLockHold)
                    closed = worker_panes.close(self.parent.id, name, lock=lock, park=ended)
                if closes:
                    self.assertEqual(closed, worker_panes.Closed())
                    self.assertNotIn(pane, self.world.locations)
                else:
                    self.assertEqual(closed, worker_panes.Kept(hold.blocker))
                    self.assertIn(pane, self.world.locations)

    def test_the_ended_process_check_keeps_the_pane_of_an_account_move_and_closes_any_other(self) -> None:
        claim = cast(moves.MemberMoveClaim, object())
        for moving in (True, False):
            with self.subTest(moving=moving):
                row = self.worker("moving" if moving else "killed")
                pane = "w1:p-" + row.name
                self.world.add(row, pane, live=False)
                claims = moves.MemberMoveClaims(admitted=claim) if moving else moves.MemberMoveClaims()
                with (patch.object(pane_launch, "read", return_value={pane: {"staff_id": str(row.id)}}),
                      patch.object(moves, "read_member_move_claims", return_value=claims),
                      patch.object(shutdown_record, "read", return_value=[]),
                      patch.object(worker_panes, "worker_dispatch_state",
                                   return_value=worker_panes.DispatchHoldsWorker("submitted pass awaits completion"))):
                    outcome = pane_end.close_ended("agents", pane, "", lock_seconds=5)
                if moving:
                    self.assertEqual(outcome, "kept: an account move owns the worker")
                    self.assertIn(pane, self.world.locations)
                else:
                    self.assertEqual(outcome, "closed")
                    self.assertNotIn(pane, self.world.locations)

    def test_the_ended_process_check_closes_a_consultation_pane_only_at_its_shell(self) -> None:
        entry = {"session_id": "thread", "name": "astra-review"}
        row = {"pane_id": "w1:p9", "label": "astra-review", "terminal_id": "terminal-9"}
        for activity, outcome in ((herdr.PaneAtShell(), "closed"),
                                  (herdr.PaneRunning(("codex",)), "kept: the consultation pane has foreground work")):
            with self.subTest(outcome=outcome):
                with (patch.object(pane_launch, "read", return_value={"w1:p9": entry}),
                      patch.object(self.world, "pane_row", return_value=row, create=True),
                      patch.object(self.world, "pane_activity", return_value=activity, create=True),
                      patch.object(self.world, "close_retained_pane", return_value=True, create=True) as close):
                    self.assertEqual(pane_end.close_ended("agents", "w1:p9", "terminal-9", lock_seconds=5), outcome)
                if outcome == "closed":
                    close.assert_called_once_with("w1:p9", terminal="terminal-9")
                else:
                    close.assert_not_called()

    def test_the_pane_sweep_checks_each_launched_pane_with_no_agent(self) -> None:
        rows: list[dict[str, object]] = [
            {"pane_id": "w1:p1", "agent": None, "terminal_id": "t1"},
            {"pane_id": "w1:p2", "agent": "codex", "terminal_id": "t2"},
            {"pane_id": "w1:p3", "agent": None, "terminal_id": "t3"},
            {"pane_id": "w1:p4", "agent": None, "terminal_id": "t4"},
        ]

        @final
        class Client:
            def listed(self, _kind: str) -> list[dict[str, object]]:
                return rows

        outcomes = {"w1:p1": "closed", "w1:p3": "closed", "w1:p4": "kept: a restart resumes the worker"}

        def check(_session: str, pane: str, _terminal: str, *, lock_seconds: float) -> str:
            self.assertEqual(lock_seconds, lib_conf.read("shutdown").number("upkeep_row_wait_seconds"))
            return outcomes[pane]

        def unrecorded(_session: str, pane: str, _terminal: str, _label: str, *, lock_seconds: float,
                       started: pane_starts.PaneStart | None = None) -> str:
            del started
            return check(_session, pane, _terminal, lock_seconds=lock_seconds)

        with (patch.object(herdr, "Herdr", return_value=Client()),
              patch.object(pane_launch, "read", return_value={"w1:p1": {}, "w1:p2": {}, "w1:p4": {}}),
              patch.object(pane_starts, "read", return_value={"w1:p3": pane_starts.PaneStart("x", 1.0), "w1:gone": pane_starts.PaneStart("y", 1.0)}),
              patch.object(pane_starts, "forget") as forget,
              patch.object(pane_end, "close_unrecorded", side_effect=unrecorded) as unrecorded_check,
              patch.object(pane_end, "close_ended", side_effect=check) as checked):
            self.assertEqual(pane_end.sweep("agents"), ["pane w1:p1: closed", "pane w1:p3: closed"])
        self.assertEqual([item.args for item in checked.call_args_list], [("agents", "w1:p1", "t1"), ("agents", "w1:p4", "t4")])
        self.assertEqual([item.args for item in unrecorded_check.call_args_list], [("agents", "w1:p3", "t3", "")])
        self.assertEqual(unrecorded_check.call_args.kwargs["started"], pane_starts.PaneStart("x", 1.0))
        forget.assert_called_once_with("agents", "w1:gone")

    def test_a_start_record_proves_a_failed_start_after_its_deadline(self) -> None:
        row = {"pane_id": "w1:p6", "label": "", "terminal_id": "terminal-6"}
        cases = ((pane_starts.PaneStart("astra-review", time.time() + 600), "kept: the agent start is under way"),
                 (pane_starts.PaneStart("astra-review", time.time() - 1), "closed"))
        for started, outcome in cases:
            with self.subTest(outcome=outcome):
                with (patch.object(self.world, "pane_row", return_value=row, create=True),
                      patch.object(self.world, "pane_activity", return_value=herdr.PaneAtShell(), create=True),
                      patch.object(self.world, "close_retained_pane", return_value=True, create=True) as close):
                    self.assertEqual(pane_end.close_unrecorded("agents", "w1:p6", "terminal-6", "", lock_seconds=5,
                                                               started=started), outcome)
                self.assertEqual(close.call_count, 1 if outcome == "closed" else 0)

    def test_the_ended_process_check_closes_the_pane_of_a_worker_that_left_staff(self) -> None:
        entry = {"staff_id": "01a00000-0000-7000-8000-000000000000"}
        row = {"pane_id": "w1:p5", "label": "gone", "terminal_id": "terminal-5"}
        with (patch.object(pane_launch, "read", return_value={"w1:p5": entry}),
              patch.object(self.world, "pane_row", return_value=row, create=True),
              patch.object(self.world, "pane_activity", return_value=herdr.PaneAtShell(), create=True),
              patch.object(self.world, "close_retained_pane", return_value=True, create=True) as close):
            self.assertEqual(pane_end.close_ended("agents", "w1:p5", "terminal-5", lock_seconds=5), "closed")
        close.assert_called_once_with("w1:p5", terminal="terminal-5")

    def test_the_ended_process_check_closes_an_ended_probe_pane_only_at_its_shell(self) -> None:
        entry = {"session_id": "probe-session", "name": "", "environment": {PROBE_ENV: "1"}}
        row = {"pane_id": "w1:p8", "label": "cc353test-6e", "terminal_id": "terminal-8"}
        for activity, outcome in ((herdr.PaneAtShell(), "closed"),
                                  (herdr.PaneRunning(("claude",)), "kept: the probe pane has foreground work")):
            with self.subTest(outcome=outcome):
                with (patch.object(pane_launch, "read", return_value={"w1:p8": entry}),
                      patch.object(self.world, "pane_row", return_value=row, create=True),
                      patch.object(self.world, "pane_activity", return_value=activity, create=True),
                      patch.object(self.world, "close_retained_pane", return_value=True, create=True) as close):
                    self.assertEqual(pane_end.close_ended("agents", "w1:p8", "terminal-8", lock_seconds=5), outcome)
                self.assertEqual(close.call_count, 1 if outcome == "closed" else 0)

    def test_a_pane_with_no_launch_record_closes_only_when_its_label_proves_a_worker_start(self) -> None:
        worker = self.worker("failedstart")
        label = worker_panes.agent_name(self.parent, worker.name)
        cases = ((label, "closed"), (worker_panes.agent_name(self.parent, "goneworker"), "closed"),
                 ("", "kept: the pane has no launch record"), ("notes", "kept: the pane has no launch record"))
        for pane_label, outcome in cases:
            with self.subTest(label=pane_label):
                row = {"pane_id": "w1:p7", "label": pane_label, "terminal_id": "terminal-7"}
                with (patch.object(self.world, "pane_row", return_value=row, create=True),
                      patch.object(self.world, "pane_activity", return_value=herdr.PaneAtShell(), create=True),
                      patch.object(self.world, "close_retained_pane", return_value=True, create=True) as close):
                    self.assertEqual(pane_end.close_unrecorded("agents", "w1:p7", "terminal-7", pane_label,
                                                               lock_seconds=5), outcome)
                self.assertEqual(close.call_count, 1 if outcome == "closed" else 0)

    def test_the_ended_process_check_writes_its_outcome_to_the_log(self) -> None:
        with TemporaryDirectory() as folder, ExitStack() as stack:
            _ = stack.enter_context(patch.object(pane_launch, "record_directory", return_value=Path(folder)))
            _ = stack.enter_context(patch.object(pane_end, "close_ended", return_value="kept: the pane holds no worker"))
            _ = stack.enter_context(redirect_stdout(io.StringIO()))
            self.assertEqual(pane_end.main(["--session", "agents", "--pane", "w1:p5"]), 0)
            line, = (Path(folder) / "pane_end.log").read_text(encoding="utf-8").splitlines()
        self.assertTrue(line.endswith(" pane w1:p5: kept: the pane holds no worker"), line)

    def test_worker_name_does_not_select_the_dispatch_role(self) -> None:
        result = self.start("impl2", "review")
        self.assertIsInstance(result, worker_panes.OpenWorker)
        kind, arguments, environment = self.world.requests[0]
        self.assertEqual(kind, "codex")
        self.assertEqual(arguments[arguments.index("--sandbox") + 1], "read-only")
        self.assertEqual(environment["UNIT_TEAM_ROLE"], "impl2")
        self.assertNotIn("STAFF_ID", environment)
        self.assertEqual(environment["TMPDIR"], str(self.root))

    def test_all_explicit_roles_reach_their_registry_settings(self) -> None:
        for role in staff.WORKER_ROLES:
            with self.subTest(role=role):
                result = self.start("worker-" + role, role)
                self.assertIsInstance(result, worker_panes.OpenWorker)
                _, arguments, environment = self.world.requests[-1]
                self.assertEqual(environment["UNIT_TEAM_ROLE"], "worker-" + role)
                self.assertEqual(arguments[arguments.index("--model") + 1], "gpt-test")
                if role in ("review", "astra-reviewer"):
                    self.assertEqual(arguments[arguments.index("--sandbox") + 1], "read-only")
                else:
                    self.assertNotEqual(arguments[arguments.index("--sandbox") + 1], "read-only")

    def test_two_workers_with_one_role_have_separate_native_ids_and_recorder_slots(self) -> None:
        first, second = self.start("left", "test"), self.start("right", "test")
        self.assertIsInstance(first, worker_panes.OpenWorker)
        self.assertIsInstance(second, worker_panes.OpenWorker)
        assert isinstance(first, worker_panes.OpenWorker) and isinstance(second, worker_panes.OpenWorker)
        self.assertNotEqual(first.row.id, second.row.id)
        self.assertNotEqual(first.terminal, second.terminal)
        self.assertEqual([request[2]["UNIT_TEAM_ROLE"] for request in self.world.requests], ["left", "right"])

    def test_first_split_uses_the_private_live_ratio_and_the_next_split_is_below_it(self) -> None:
        config = self.root / "conf/direct.conf"
        write_text_atomic(config, config.read_text().replace("worker_split_ratio=0.667", "worker_split_ratio=0.25"))
        first = self.start("first")
        self.assertIsInstance(first, worker_panes.OpenWorker)
        assert isinstance(first, worker_panes.OpenWorker)
        self.assertEqual(self.world.launches[0], herdr.SplitPane("w1:p0", "right", 0.25, "unit-first"))
        write_text_atomic(config, config.read_text().replace("worker_split_ratio=0.25", "worker_split_ratio=0.75"))
        second = self.start("second")
        self.assertIsInstance(second, worker_panes.OpenWorker)
        self.assertEqual(self.world.launches[1], herdr.SplitPane(first.pane, "down", 0.75, "unit-second"))

    def failed_native_split(self, session: str, destination: herdr.SplitPane,
                            prepared: herdr.PreparedAgentEnvironment, kind: str, arguments: list[str],
                            opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt, timeout_ms: int, *,
                            agent: str, agent_name: str | herdr.AgentNameSource,
                            code: str = "pane_not_found",
                            configured: LaunchConfiguration = member_launch.LAUNCH_WITHOUT_STAFF) -> herdr.AgentLaunched:
        panes = deepcopy(self.world.locations)
        launches = self.world.launches.copy()
        path = pane_launch.record_directory() / f"{session}.json"
        records = pane_launch.read_valid_entries(path)
        with (patch.object(self.world, "result", side_effect=herdr_types.HerdrFailure(
                    f"herdr pane split: {code}: pane not found", code)) as split,
              patch.object(self.world, "label_pane") as label,
              patch.object(self.world, "run_in_pane") as run,
              patch.object(herdr, "start_agent") as start,
              patch.object(pane_launch, "write") as write,
              self.assertRaises(herdr_types.HerdrFailure) as failed):
            _ = LAUNCH_PREPARED_AGENT(session, destination, prepared, kind, arguments, opening, timeout_ms,
                                     agent=agent, agent_name=agent_name, client=self.world, configured=configured)
        self.assertEqual(split.call_count, 1)
        self.assertEqual(split.call_args.args[:3], ("pane", "split", destination.of_pane))
        label.assert_not_called()
        run.assert_not_called()
        start.assert_not_called()
        write.assert_not_called()
        self.assertEqual(self.world.locations, panes)
        self.assertEqual(self.world.launches, launches)
        self.assertEqual(pane_launch.read_valid_entries(path), records)
        raise failed.exception

    def start_with_closing_anchor(self, *, hook_before_selection: bool) -> None:
        from scripts.herdr import turn_end

        siblings = [self.start(role, role) for role in ("fix", "review", "test")]
        assert all(isinstance(result, worker_panes.OpenWorker) for result in siblings)
        sibling = siblings[-1]
        assert isinstance(sibling, worker_panes.OpenWorker)
        attempts: list[herdr.SplitPane] = []

        def start_during_close(close_anchor: Callable[[], None]) -> worker_panes.WorkerStart:
            def split(session: str, destination: herdr.NewTab | herdr.SplitPane | herdr.ExistingPane,
                      prepared: herdr.PreparedAgentEnvironment, kind: str, arguments: list[str],
                      opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt, timeout_ms: int, *, agent: str,
                      agent_name: str | herdr.AgentNameSource = herdr.AgentNameSource.MEMBER_REFERENCE,
                      configured: LaunchConfiguration = member_launch.LAUNCH_WITHOUT_STAFF) -> herdr.AgentLaunched:
                assert isinstance(destination, herdr.SplitPane)
                attempts.append(destination)
                if len(attempts) == 1:
                    self.assertEqual(destination.of_pane, sibling.pane)
                    close_anchor()
                    self.assertNotIn(sibling.pane, self.world.locations)
                    return self.failed_native_split(session, destination, prepared, kind, arguments, opening,
                                                    timeout_ms, agent=agent, agent_name=agent_name, configured=configured)
                self.assertEqual(len(attempts), 2)
                self.assertEqual(destination, herdr.SplitPane("w1:p0", "right", 0.667, "unit-impl"))
                return self.world.launch(session, destination, prepared, kind, arguments, opening, timeout_ms,
                                         agent=agent, agent_name=agent_name, configured=configured)

            with patch.object(herdr, "launch_prepared_agent", side_effect=split):
                return self.start("impl")

        event = turn_end.WorkerEvent(str(sibling.row.current_session), reply="ready")
        with redirect_stderr(io.StringIO()) as notes:
            if hook_before_selection:
                close = worker_panes.close
                starts: list[worker_panes.WorkerStart] = []

                def close_during_selection(parent: worker_panes.StaffId, name: staff.WorkerName, *,
                                           lock: worker_panes.WorkerLockHold | worker_panes.WorkerLockAtUse
                                               = worker_panes.WorkerLockAtUse.ACQUIRE
                                           ) -> worker_panes.Closed | worker_panes.Kept | worker_panes.UncertainWorker:
                    self.assertIsInstance(lock, worker_panes.WorkerLockHold)
                    closed: list[worker_panes.Closed | worker_panes.Kept | worker_panes.UncertainWorker] = []

                    def close_anchor() -> None:
                        closed.append(close(parent, name, lock=lock))

                    starts.append(start_during_close(close_anchor))
                    self.assertEqual(len(closed), 1)
                    return closed[0]

                with patch.object(worker_panes, "close", side_effect=close_during_selection):
                    self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.IGNORED)
                self.assertEqual(len(starts), 1)
                result = starts[0]
            else:
                def close_anchor() -> None:
                    self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.IGNORED)

                result = start_during_close(close_anchor)
        self.assertIsInstance(result, worker_panes.OpenWorker, notes.getvalue())
        assert isinstance(result, worker_panes.OpenWorker)
        self.assertIn(result.pane, self.world.locations)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(len(self.world.launches), 4)
        self.assertEqual(self.world.closed, [(sibling.pane, sibling.terminal)])

    def test_first_implementation_split_keeps_its_anchor_until_ready_hooks_can_close_it(self) -> None:
        self.start_with_closing_anchor(hook_before_selection=False)

    def test_sibling_split_falls_back_when_the_ready_hook_already_holds_the_worker_lock(self) -> None:
        self.start_with_closing_anchor(hook_before_selection=True)

    def start_after_siblings_close_before_layout(self, *, parent_in_layout: bool) -> None:
        from scripts.herdr import turn_end

        siblings = [self.start(role, role) for role in ("fix", "review", "test")]
        assert all(isinstance(result, worker_panes.OpenWorker) for result in siblings)
        opened = [result for result in siblings if isinstance(result, worker_panes.OpenWorker)]
        request = self.world.socket_request
        closed = False

        def export_after_close(method: str, **params: object) -> dict[str, object]:
            nonlocal closed
            if method == "layout.export" and not closed:
                closed = True
                for sibling in opened:
                    self.assertEqual(turn_end.handle(turn_end.WorkerEvent(str(sibling.row.current_session), reply="ready")),
                                     turn_end.TurnOutcome.IGNORED)
                self.assertEqual(set(self.world.locations), {"w1:p0"})
                if not parent_in_layout:
                    return {"layout": {"root": {"type": "pane", "pane_id": "w1:unrelated"}}}
            return request(method, **params)

        with patch.object(self.world, "socket_request", side_effect=export_after_close), redirect_stderr(io.StringIO()) as notes:
            result = self.start("impl")
        self.assertTrue(closed)
        self.assertEqual(self.world.closed, [(sibling.pane, sibling.terminal) for sibling in opened])
        if parent_in_layout:
            self.assertIsInstance(result, worker_panes.OpenWorker, notes.getvalue())
            self.assertEqual(len(self.world.launches), 4)
            self.assertEqual(self.world.launches[-1], herdr.SplitPane("w1:p0", "right", 0.667, "unit-impl"))
        else:
            self.assertIsInstance(result, worker_panes.UncertainWorker)
            assert isinstance(result, worker_panes.UncertainWorker)
            self.assertEqual(result.reason, "worker panes are absent from the split tree")
            self.assertEqual(len(self.world.launches), 3)

    def test_all_siblings_closed_before_layout_use_the_parent_anchor(self) -> None:
        self.start_after_siblings_close_before_layout(parent_in_layout=True)

    def test_a_layout_without_siblings_or_the_parent_keeps_the_start_uncertain(self) -> None:
        self.start_after_siblings_close_before_layout(parent_in_layout=False)

    def assert_split_failures(self, *, sibling: bool, codes: tuple[str, ...]) -> None:
        if sibling:
            self.assertIsInstance(self.start("fix", "fix"), worker_panes.OpenWorker)
        attempts: list[herdr.SplitPane] = []

        def split(session: str, destination: herdr.NewTab | herdr.SplitPane | herdr.ExistingPane,
                  prepared: herdr.PreparedAgentEnvironment, kind: str, arguments: list[str],
                  opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt, timeout_ms: int, *, agent: str,
                  agent_name: str | herdr.AgentNameSource = herdr.AgentNameSource.MEMBER_REFERENCE,
                  configured: LaunchConfiguration = member_launch.LAUNCH_WITHOUT_STAFF) -> herdr.AgentLaunched:
            assert isinstance(destination, herdr.SplitPane)
            attempts.append(destination)
            self.assertLessEqual(len(attempts), len(codes))
            return self.failed_native_split(session, destination, prepared, kind, arguments, opening,
                timeout_ms, agent=agent, agent_name=agent_name, code=codes[len(attempts) - 1], configured=configured)

        with patch.object(herdr, "launch_prepared_agent", side_effect=split), redirect_stderr(io.StringIO()):
            result = self.start("failed")
        self.assertIsInstance(result, worker_panes.UncertainWorker)
        self.assertEqual(len(attempts), len(codes))
        if sibling:
            self.assertNotEqual(attempts[0].of_pane, "w1:p0")
        else:
            self.assertEqual(attempts[0].of_pane, "w1:p0")
        if len(codes) == 2:
            self.assertEqual(attempts[1], herdr.SplitPane("w1:p0", "right", 0.667, "unit-failed"))

    def test_other_split_errors_do_not_retry_from_the_parent(self) -> None:
        self.assert_split_failures(sibling=True, codes=("split_failed",))

    def test_a_missing_parent_anchor_does_not_retry(self) -> None:
        self.assert_split_failures(sibling=False, codes=("pane_not_found",))

    def test_a_failed_parent_fallback_does_not_retry(self) -> None:
        self.assert_split_failures(sibling=True, codes=("pane_not_found", "pane_not_found"))

    def test_start_rerun_after_agent_exit_keeps_the_same_pane(self) -> None:
        row = self.worker(family="codex")
        self.world.add(row, "w1:p1", live=False)
        with patch.object(self.world, "pane_activity", side_effect=AssertionError("no activity check")):
            result = self.start()
        self.assertIsInstance(result, worker_panes.OpenWorker)
        assert isinstance(result, worker_panes.OpenWorker)
        self.assertEqual((result.row.id, result.row.current_session, result.pane, result.terminal),
                         (row.id, row.current_session, "w1:p1", "terminal-w1:p1"))
        self.assertEqual(self.world.launches, [herdr.ExistingPane("w1:p1", "terminal-w1:p1")])
        self.assertEqual(self.world.requests[0][1][:2], ["resume", row.current_session])
        self.assertIn("--no-daemon", self.world.requests[0][1])
        self.assertEqual(self.prompts(), [])
        self.assertEqual(self.world.closed, [])

    def test_incomplete_start_keeps_the_agent_and_does_not_launch_twice(self) -> None:
        _ = write_registry(self.root / "conf/models.conf", {
            'roles': {'worker.implement': 'claude:opus:high, codex:gpt-test:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high'},
        }, update=True)
        self.world.outcome = herdr.PromptNotSubmitted("startup prompt not submitted")
        result = self.start()
        self.assertIsInstance(result, worker_panes.IncompleteStart)
        assert isinstance(result, worker_panes.IncompleteStart)
        self.dispatch(result.row, "impl")
        repeated = self.start()
        self.assertIsInstance(repeated, worker_panes.OpenWorker)
        self.assertEqual(len(self.world.launches), 1)
        self.assertIn(result.pane, self.world.locations)

    def test_family_change_keeps_busy_workers_and_live_detached_results(self) -> None:
        from scripts.agents import detached_run_process

        cases = (("open", "working", False, False, False),
                 ("open", "idle", True, False, False),
                 ("stopped", "idle", True, False, False),
                 ("closed", "idle", True, False, False),
                 ("closed", "idle", False, True, False),
                 ("closed", "idle", True, False, True))
        for index, (source_state, status, detached, unfinished, earlier) in enumerate(cases, 1):
            with self.subTest(source_state=source_state, detached=detached, unfinished=unfinished, earlier=earlier):
                row = self.worker(f"switch-{index}", family="claude")
                pane = f"w1:p{index}"
                if source_state != "closed":
                    self.world.add(row, pane, family="claude", live=source_state == "open")
                    self.world.locations[pane]["agent_status"] = status
                if unfinished:
                    self.dispatch(row, "impl")
                    progress_history.save_dispatch_delivery(self.root / "run", "dispatch-" + row.name,
                        pass_recorder.DispatchDelivery("saved prompt", "dispatch-" + row.name, str(self.root / "reply"), "",
                                                          progress_history.NO_COMPLETION_ACTIONS))
                else:
                    self.completed_dispatch(row, "impl")
                if status == "working":
                    source = worker_admission.transcript_source(row, staff.ClaudeBackend())
                    with source.open("a") as stream:
                        _ = stream.write(json.dumps({"type": "user", "message": {
                            "role": "user", "content": "Continue the task."}}) + "\n")
                source_run = self.root / "run"
                if earlier:
                    source_run = self.worker_run("z-source", "unit", self.parent.current_session,
                        passes=({"worker_name": row.name, "kind": "impl", "status": "completed", "started_at": 10},))
                    destination_run = self.worker_run("a-destination", "unit", self.parent.current_session, director_run=True)
                    self.assertNotEqual(worker_panes.worker_run(row), destination_run)
                record = source_run / "detached_runs/private-run.json"
                saved: detached_runs.RunRecord = {
                    "worker": row.name, "staff_id": row.id, "run_id": record.stem, "log": str(record.with_suffix(".log")),
                    "status": "running" if detached else "finished", "pid": 998901, "command": ["true"],
                    "label": "private verification", "started_at": time.time(), "session_dir": str(source_run),
                    "director_dir": str(source_run), "done_message_file": "",
                }
                write_text_atomic(record, json.dumps(saved))
                before = self.staff_state(), self.world.foreground.copy(), len(self.world.launches), self.world.stops.copy()

                def release(source: staff.StaffRow, backend: staff.ClaudeBackend | staff.CodexBackend | staff.BackendUnavailable) -> SourceReleased:
                    del backend
                    _ = self.world.stop(source, self.world)
                    return SourceReleased()

                def supervisor(pid: int, path: Path) -> bool:
                    return pid == 998901 and path == record

                with (patch.object(detached_run_process, "supervises", side_effect=supervisor),
                      patch.object(stop_resume, "release_source", side_effect=release) as released):
                    changed = self.start(row.name)
                self.assertIsInstance(changed, worker_panes.StartRefused)
                assert isinstance(changed, worker_panes.StartRefused)
                reason = ("detached run is live" if detached else "submitted pass awaits completion"
                          if unfinished else "agent state is working")
                self.assertIn(reason, changed.detail)
                released.assert_not_called()
                self.assertEqual((self.staff_state(), self.world.foreground, len(self.world.launches), self.world.stops), before)

    def test_restored_family_change_launches_with_catch_up_and_keeps_the_receipt(self) -> None:
        self.use_test_parent()
        _ = write_config_fixture(self.root / "conf/machines.conf")
        row = self.worker("i1716-00e4a339-3b-review", family="claude")
        row = staff.publish_owner(row, row.current_session, "claude", remote.local_machine(),
                                  started_at=datetime.now(timezone.utc))
        run = self.run_state()
        context = run / "catch-up.md"
        content = b"Saved catch-up context.\n"
        _ = context.write_bytes(content)
        completion = "restored-assignment"
        opening = f"Read the catch-up context in {json.dumps(str(context))}."
        line = (f"{opening} Read the unchanged prompt file {json.dumps(str(run / 'prompt.md'))}. "
                f"End your final reply with this line alone: DONE {completion}\n")
        passed: dict[str, object] = {
            "instance_id": completion, "worker_id": row.id, "kind": "review", "status": "active", "started_at": 2,
            "delivery": {"line": line, "completion_id": completion, "reply_file": str(run / "reply.md")},
        }
        pass_recorder.set_assignment_delivery_state(passed, completion, pass_recorder.AssignmentDeliveryState.ACCEPTED)
        state: dict[str, object] = {"owner_staff_id": self.parent.id, "pass": {row.name: passed}}
        pass_recorder.write_state(run, state)
        refused = self.start(row.name, "review")
        assert isinstance(refused, worker_panes.StartRefused), refused
        self.assertEqual(refused.detail, "submitted pass awaits completion")
        self.assertEqual(self.world.launches, [])

        source = worker_admission.transcript_source(row, staff.ClaudeBackend())
        source.unlink()
        missing = self.start(row.name, "review")
        assert isinstance(missing, worker_panes.StartRefused), missing
        missing_transcript = "completion evidence is unavailable: no source transcript found"
        self.assertEqual(missing.detail, missing_transcript)

        recovery = {"completion_id": completion, "catch_up_file": str(context),
                    "artifact_hashes": {str(context): sha256(content).hexdigest()}}
        passed["assignment_recovery"] = {**recovery, "artifact_hashes": {str(context): "0" * 64}}
        other_completion = "earlier-assignment"
        earlier = {**passed, "instance_id": other_completion, "started_at": 1,
                   "delivery": {"line": line.replace(completion, other_completion), "completion_id": other_completion},
                   "assignment_recovery": {**recovery, "completion_id": other_completion}}
        pass_recorder.set_assignment_delivery_state(earlier, other_completion, pass_recorder.AssignmentDeliveryState.ACCEPTED)
        pass_recorder.write_state(run, {**state, "pass": {row.name: passed, "earlier": earlier}})
        damaged = self.start(row.name, "review")
        assert isinstance(damaged, worker_panes.StartRefused), damaged
        self.assertEqual(damaged.detail, missing_transcript)
        self.assertEqual(self.world.launches, [])

        passed["assignment_recovery"] = recovery
        pass_recorder.write_state(run, state)
        saved_pass = pass_recorder.state_path(run).read_bytes()
        self.assertEqual(worker_panes.can_close(worker_panes.ClosedWorker(row)),
                         worker_panes.Kept(missing_transcript))
        self.world.outcome = herdr.PromptNotSubmitted("pane is starting; prompt retained", state="not_sent")

        with (patch.object(stop_resume, "release_source", return_value=SourceReleased()) as release,
              patch.object(worker_admission, "extract_transcript", side_effect=AssertionError("read the full transcript")),
              patch.object(worker_panes, "first_turn_session", wraps=worker_panes.first_turn_session) as identify,
              patch.object(herdr, "launch_prepared_agent", side_effect=self.world.launch) as launch):
            opened = self.start(row.name, "review")

        assert isinstance(opened, worker_panes.OpenWorker), opened
        self.assertEqual(opened.row.id, row.id)
        self.assertNotEqual(opened.row.current_session, row.current_session)
        release.assert_called_once_with(row, staff.ClaudeBackend())
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[5], herdr.OpeningPrompt(opening))
        identify.assert_called_once_with(self.world, opened.pane, opened.terminal)
        entries = pane_launch.read(pane_launch.record_directory() / f"{self.world.session}.json")
        self.assertEqual(entries[opened.pane].get("staff_id"), opened.row.id)
        self.assertEqual(pane_launch.agent_kind(entries[opened.pane]), "codex")
        self.assertEqual(pane_reader.pane_session(self.world.locations[opened.pane]), opened.row.current_session)
        probe, catch_up = self.prompts()
        self.assertIn("Reply with ready. Do not use tools.", probe[3])
        self.assertIn(opening, catch_up[3])
        self.assertEqual(catch_up[4:], ("--wait", "--until", "working", "--until", "blocked", "--timeout", "90000"))
        self.assertEqual(pass_recorder.state_path(run).read_bytes(), saved_pass)

    def test_worker_launch_without_a_family_handoff_has_no_opening(self) -> None:
        with patch.object(herdr, "launch_prepared_agent", side_effect=self.world.launch) as launch:
            opened = self.start()
        self.assertIsInstance(opened, worker_panes.OpenWorker)
        launch.assert_called_once()
        self.assertIsInstance(cast(object, launch.call_args.args[5]), herdr.NoOpeningPrompt)

    def test_family_change_publication_failure_stops_the_destination_and_retries(self) -> None:
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"HERDR_PANE_RECORD_DIR": str(self.root / "switch-pane-records")})))

        def started(session: str, destination: herdr.NewTab | herdr.SplitPane | herdr.ExistingPane,
                    prepared: herdr.PreparedAgentEnvironment, kind: str, arguments: list[str],
                    opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt, timeout_ms: int, *, agent: str,
                    reported_unknown: str = "",
                    agent_name: str | herdr.AgentNameSource = herdr.AgentNameSource.MEMBER_REFERENCE,
                    configured: LaunchConfiguration = member_launch.LAUNCH_WITHOUT_STAFF) -> herdr.AgentLaunched:
            result = self.world.launch(session, destination, prepared, kind, arguments, opening, timeout_ms,
                                       agent=agent, reported_unknown=reported_unknown, agent_name=agent_name,
                                       configured=configured)
            process = self.world.processes[self.world.foreground[result.pane][0]]
            entry = pane_launch.launch(result.pane, process.identity.id, str(prepared.directory), prepared.env,
                                       [kind, *arguments], kind=cast(Literal["claude", "codex"], kind))
            pane_launch.write(pane_launch.record_directory() / "TEST-switch.json", entry)
            return result

        families: tuple[Literal["claude", "codex"], ...] = ("claude", "codex")
        for family in families:
            for source_state in ("open", "exiting", "closed"):
                for failure in ("publication", "native-proof", "persistent-native-proof", "replacement-native-proof", "none"):
                    with self.subTest(family=family, source_state=source_state, failure=failure):
                        self.world.foreground = {"w1:p0": self.world.foreground["w1:p0"]}
                        destination_family: Literal["claude", "codex"] = "codex" if family == "claude" else "claude"
                        _ = write_registry(self.root / "conf/models.conf", {
                            'roles': {'worker.implement': 'claude:opus:high, codex:gpt-test:high' if destination_family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high' if destination_family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high' if destination_family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high' if destination_family == 'claude' else 'codex:gpt-test:high, claude:opus:xhigh'},
                        })
                        row = self.worker(f"retry-{family}-{source_state}-{failure}", family=family)
                        if family == "claude" and failure == "none":
                            row = staff.set_home(row.id, staff.SessionHome(self.root / ".claude1"))
                        source_pane = f"w1:p{len(self.world.used_panes) + 1}"
                        source_terminal = "terminal-" + source_pane
                        if source_state != "closed":
                            self.world.add(row, source_pane, family=family, terminal=source_terminal)
                            if source_state == "exiting":
                                self.world.exiting_panes.add(source_pane)
                        self.completed_dispatch(row, "impl")
                        before = self.staff_state()
                        launch_count = len(self.world.launches)
                        locations = set(self.world.locations)
                        used_panes = self.world.used_panes.copy()
                        closed = self.world.closed.copy()
                        if source_state != "closed":
                            locations.remove(source_pane)
                            closed.append((source_pane, source_terminal))
                        native = self.world.native_session
                        codex_native = worker_panes.first_turn_session
                        proof_failed = False
                        proof_inputs: list[tuple[str, ...]] = []
                        proof_signals: list[tuple[int, int]] = []
                        replacement_identity = fixture_runtime_id("replacement-" + row.name)
                        replacement_terminals: list[str] = []

                        def replace_after_proof(pane: str) -> None:
                            if failure != "replacement-native-proof":
                                return
                            replacement_terminals.append(cast(str, self.world.locations[pane]["terminal_id"]))
                            self.world.activate(replacement_identity, pane, destination_family)
                            pid = self.world.foreground[pane][0]
                            process_root = self.world.process_root / str(pid)
                            process_root.mkdir(parents=True, exist_ok=True)
                            write_text_atomic(process_root / "stat", f"{pid} (fixture) S " + "0 " * 18 + "2\n")
                            fixture_session(replacement_identity, staff.ClaudeBackend() if destination_family == "claude"
                                            else staff.CodexBackend(self.root / "codex"))
                            self.world.locations[pane]["agent_session"] = {"value": replacement_identity}

                        def release(source: staff.StaffRow, backend: staff.ClaudeBackend | staff.CodexBackend | staff.BackendUnavailable) -> SourceReleased:
                            del backend
                            _ = self.world.stop(source, self.world)
                            return SourceReleased()

                        def prove_native(pane: str, kind: str, timeout: float, *,
                                         pane_row: Mapping[str, object] | pane_reader.PaneNotRead = pane_reader.PANE_NOT_READ) -> str:
                            nonlocal proof_failed
                            identity = native(pane, kind, timeout, pane_row=pane_row)
                            if (len(self.world.launches) > launch_count and (kind == "claude" or proof_failed)
                                    and (not proof_failed or failure == "persistent-native-proof")):
                                if not proof_failed:
                                    proof_inputs.extend(self.world.commands)
                                    proof_signals.extend(self.world.signals)
                                proof_failed = True
                                replace_after_proof(pane)
                                raise herdr_types.HerdrFailure("native proof interrupted")
                            return identity

                        def prove_codex(client: herdr.Herdr, pane: str, terminal: str) -> str:
                            nonlocal proof_failed
                            _ = codex_native(client, pane, terminal)
                            proof_inputs.extend(self.world.commands)
                            proof_signals.extend(self.world.signals)
                            proof_failed = True
                            replace_after_proof(pane)
                            raise herdr_types.HerdrFailure("native proof interrupted")

                        with patch.object(stop_resume, "release_source", side_effect=release):
                            with ExitStack() as faults:
                                if family == "claude" and failure == "none":
                                    _ = faults.enter_context(patch.object(herdr, "launch_prepared_agent", side_effect=started))
                                if failure == "publication":
                                    _ = faults.enter_context(patch.object(staff, "update_current_session",
                                        side_effect=staff.StaffRefused("publication unavailable")))
                                elif failure in ("native-proof", "persistent-native-proof", "replacement-native-proof"):
                                    _ = faults.enter_context(patch.object(self.world, "native_session", side_effect=prove_native))
                                    _ = faults.enter_context(patch.object(worker_panes, "first_turn_session", side_effect=prove_codex))
                                failed = self.start(row.name)
                            launched_destination = self.world.launches[-1]
                            self.assertIsInstance(launched_destination, herdr.SplitPane)
                            pane, = self.world.used_panes - used_panes
                            terminal = "terminal-" + pane
                            if source_state != "closed":
                                self.assertNotIn(source_pane, self.world.locations)
                                self.assertNotEqual(pane, source_pane)
                            if failure == "none":
                                self.assertIsInstance(failed, worker_panes.OpenWorker)
                                assert isinstance(failed, worker_panes.OpenWorker)
                                self.assertEqual((failed.row.id, failed.row.parent), (row.id, row.parent))
                                self.assertNotEqual(failed.row.current_session, row.current_session)
                                self.assertEqual(len(self.world.launches), launch_count + 1)
                                self.assertEqual(self.world.closed, closed)
                                if family == "claude":
                                    self.assertEqual(failed.row.home, staff.SessionHome(Path(self.world.requests[-1][2]["CODEX_HOME"])))
                                    self.assertEqual(staff.by_id(row.id), failed.row)
                                continue
                            self.assertIsInstance(failed, worker_panes.UncertainWorker)
                            self.assertEqual(staff.by_id(row.id), row)
                            self.assertEqual(self.staff_state(), before)
                            if failure in ("persistent-native-proof", "replacement-native-proof"):
                                assert isinstance(failed, worker_panes.UncertainWorker)
                                self.assertIn(pane, failed.reason)
                                self.assertIn("native proof interrupted", failed.reason)
                                self.assertIn(pane, self.world.foreground)
                                self.assertEqual(self.world.commands, proof_inputs)
                                self.assertEqual(self.world.signals, proof_signals)
                                self.assertEqual(self.world.closed, closed)
                                if failure == "replacement-native-proof":
                                    pid = self.world.foreground[pane][0]
                                    self.assertEqual(self.world.processes[pid].identity.id, replacement_identity)
                                    self.assertEqual([self.world.locations[pane]["terminal_id"]], replacement_terminals)
                                continue
                            self.assertNotIn(pane, self.world.foreground)
                            self.assertNotIn(pane, self.world.locations)
                            self.assertEqual(len(self.world.launches), launch_count + 1)
                            self.assertEqual(set(self.world.locations), locations)
                            self.assertEqual(self.world.closed, closed + [(pane, terminal)])
                            retry_panes = self.world.used_panes.copy()
                            repeated = self.start(row.name)
                        self.assertIsInstance(repeated, worker_panes.OpenWorker)
                        assert isinstance(repeated, worker_panes.OpenWorker)
                        retry_pane, = self.world.used_panes - retry_panes
                        self.assertEqual((repeated.row.id, repeated.row.parent, repeated.pane, repeated.terminal),
                                         (row.id, row.parent, retry_pane, "terminal-" + retry_pane))
                        self.assertNotEqual(retry_pane, pane)
                        self.assertNotEqual(repeated.row.current_session, row.current_session)
                        self.assertEqual(len(self.world.launches), launch_count + 2)
                        self.assertIsInstance(self.world.launches[-1], herdr.SplitPane)
                        self.assertEqual(set(self.world.locations), locations | {retry_pane})
                        self.assertEqual(self.world.closed, closed + [(pane, terminal)])

    def test_family_change_cleanup_keeps_an_unproved_terminal_without_input(self) -> None:
        families: tuple[Literal["claude", "codex"], ...] = ("claude", "codex")
        for family in families:
            for source_state in ("open", "closed"):
                for terminal_state in ("missing", "changed"):
                    with self.subTest(family=family, source_state=source_state, terminal_state=terminal_state):
                        self.world.foreground = {"w1:p0": self.world.foreground["w1:p0"]}
                        destination_family = "codex" if family == "claude" else "claude"
                        _ = write_registry(self.root / "conf/models.conf", {
                            'roles': {'worker.implement': 'claude:opus:high, codex:gpt-test:high' if destination_family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high' if destination_family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high' if destination_family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high' if destination_family == 'claude' else 'codex:gpt-test:high, claude:opus:xhigh'},
                        })
                        row = self.worker(f"retained-{family}-{source_state}-{terminal_state}", family=family)
                        closed = self.world.closed.copy()
                        if source_state == "open":
                            source_pane = f"w1:p{len(self.world.used_panes) + 1}"
                            self.world.add(row, source_pane, family=family)
                            closed.append((source_pane, "terminal-" + source_pane))
                        self.completed_dispatch(row, "impl")
                        before = self.staff_state()
                        retained: list[str] = []
                        inputs: list[tuple[str, ...]] = []
                        signals: list[tuple[int, int]] = []

                        def release(source: staff.StaffRow, backend: staff.ClaudeBackend | staff.CodexBackend | staff.BackendUnavailable) -> SourceReleased:
                            del backend
                            _ = self.world.stop(source, self.world)
                            return SourceReleased()

                        def refuse(old: str, new: str) -> staff.StaffRow:
                            self.assertEqual(old, row.current_session)
                            pane = next(pane for pane, (pid, _, _) in self.world.foreground.items()
                                        if self.world.processes[pid].current_identity == new)
                            retained.append(pane)
                            self.world.locations[pane]["terminal_id"] = "" if terminal_state == "missing" else "replacement-terminal"
                            inputs.extend(self.world.commands)
                            signals.extend(self.world.signals)
                            raise staff.StaffRefused("publication unavailable")

                        with (patch.object(stop_resume, "release_source", side_effect=release),
                              patch.object(staff, "update_current_session", side_effect=refuse)):
                            failed = self.start(row.name)
                        self.assertIsInstance(failed, worker_panes.UncertainWorker)
                        assert isinstance(failed, worker_panes.UncertainWorker)
                        self.assertEqual(self.staff_state(), before)
                        self.assertEqual(staff.by_id(row.id), row)
                        self.assertEqual(len(retained), 1)
                        self.assertIn(retained[0], failed.reason)
                        self.assertIn("terminal", failed.reason)
                        self.assertIn(retained[0], self.world.foreground)
                        self.assertEqual(self.world.commands, inputs)
                        self.assertEqual(self.world.signals, signals)
                        self.assertEqual(self.world.closed, closed)

    def test_failed_publication_closes_its_backend_and_retries_once(self) -> None:
        with patch.object(staff, "ensure_worker", side_effect=staff.StaffRefused("fixture publication failure")):
            failed = self.start()
        self.assertIsInstance(failed, worker_panes.UnpublishedWorker)
        self.assertEqual(staff.snapshot().find(kind="worker", parent=self.parent.id), [])
        self.assertEqual(len(self.world.launches), 1)
        repeated = self.start()
        self.assertIsInstance(repeated, worker_panes.OpenWorker)
        self.assertEqual(len(self.world.launches), 2)
        self.assertEqual(len(staff.snapshot().find(kind="worker", parent=self.parent.id)), 1)

    def test_start_rerun_after_split_reuses_the_labelled_shell(self) -> None:
        self.world.interrupt = "split"
        try:
            _ = self.start()
        except OSError:
            pass
        self.assertEqual(len(self.world.locations), 2)
        pane = next(key for key in self.world.locations if key != "w1:p0")
        terminal = self.world.locations[pane]["terminal_id"]
        repeated = self.start()
        self.assertIsInstance(repeated, worker_panes.OpenWorker)
        self.assertEqual(self.world.launches[-1], herdr.ExistingPane(pane, str(terminal)))
        self.assertEqual(len(self.world.locations), 2)
        self.assertEqual(self.world.closed, [])

    def test_start_rerun_after_agent_start_publishes_the_existing_backend(self) -> None:
        for shown in (None, "old-worker-title"):
            with self.subTest(native_title=shown):
                case = WorkerPaneTests()
                case.setUp()
                try:
                    case.world.interrupt = "agent"
                    _ = case.start("native-reviewer", "review")
                    pane = "w1:p1"
                    pid = case.world.foreground[pane][0]
                    process = case.world.processes[pid]
                    case.world.processes[pid] = pane_reader.NativeAgentProcess(
                        pane_reader.PaneSessionReport(process.identity.id), process.started, process.environment)
                    entry = pane_launch.launch(pane, process.identity.id, str(case.root),
                        process.environment, ["codex", "-n", "native-reviewer"], kind="codex")
                    pane_launch.write(pane_launch.record_directory() / "agents.json", entry)
                    case.world.locations[pane]["label"] = shown
                    foreign = case.worker("foreign-reviewer", family="codex")
                    case.world.add(foreign, "w1:p8", family="codex", label="native-reviewer")
                    result = case.start("native-reviewer", "review")
                    self.assertIsInstance(result, worker_panes.OpenWorker)
                    assert isinstance(result, worker_panes.OpenWorker)
                    self.assertEqual((result.row.current_session, result.pane), (process.identity.id, pane))
                    self.assertEqual(len(case.world.launches), 1)
                    self.assertEqual(case.world.closed, [])
                finally:
                    case.doCleanups()

        self.world.interrupt = "agent"
        try:
            _ = self.start()
        except OSError:
            pass
        identity = self.world.processes[self.world.foreground["w1:p1"][0]].identity.id
        result = self.start()
        self.assertIsInstance(result, worker_panes.OpenWorker)
        assert isinstance(result, worker_panes.OpenWorker)
        self.assertEqual((result.row.current_session, result.pane), (identity, "w1:p1"))
        self.assertEqual(len(self.world.launches), 1)
        self.assertEqual(self.world.closed, [])

    def test_proved_codex_start_survives_an_interruption_before_admission(self) -> None:
        publish = worker_admission.publish
        def interrupted(*arguments: object, **options: object) -> object:
            del arguments, options
            raise KeyboardInterrupt("interrupted before admission")
        with patch.object(worker_admission, "publish", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                _ = self.start("proved-reviewer", "review")
        self.assertEqual(staff.snapshot().find(kind="worker", parent=self.parent.id), [])
        self.world.locations["w1:p1"]["label"] = "changed display"
        with patch.object(worker_admission, "publish", wraps=publish):
            result = self.start("proved-reviewer", "review")
        self.assertIsInstance(result, worker_panes.OpenWorker)
        assert isinstance(result, worker_panes.OpenWorker)
        self.assertEqual(result.pane, "w1:p1")
        self.assertEqual(len(self.world.launches), 1)

    def test_recovered_codex_proof_survives_an_interruption_before_admission(self) -> None:
        self.world.interrupt = "agent"
        _ = self.start("proved-reviewer", "review")
        publish = worker_admission.publish
        def interrupted(*arguments: object, **options: object) -> object:
            del arguments, options
            raise KeyboardInterrupt("interrupted before admission")
        with patch.object(worker_admission, "publish", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                _ = self.start("proved-reviewer", "review")
        self.assertEqual(staff.snapshot().find(kind="worker", parent=self.parent.id), [])
        self.world.locations["w1:p1"]["label"] = "changed display"
        with patch.object(worker_admission, "publish", wraps=publish):
            result = self.start("proved-reviewer", "review")
        self.assertIsInstance(result, worker_panes.OpenWorker)
        assert isinstance(result, worker_panes.OpenWorker)
        self.assertEqual(result.pane, "w1:p1")
        self.assertEqual(len(self.world.launches), 1)

    def test_interrupted_start_keeps_a_failed_native_read_uncertain(self) -> None:
        self.world.interrupt = "agent"
        _ = self.start("unreadable-reviewer", "review")
        native = pane_launch.native_sessions
        def failed(client: pane_launch.NativePaneServer, pane: Mapping[str, object]) -> set[str]:
            if pane["pane_id"] == "w1:p1":
                raise OSError("native process read failed")
            return native(client, pane)
        with patch.object(pane_launch, "native_sessions", side_effect=failed):
            result = self.start("unreadable-reviewer", "review")
        self.assertIsInstance(result, worker_panes.ProcessUnknownWorker)
        self.assertEqual(len(self.world.launches), 1)

    def test_interrupted_test_start_requires_the_test_account_to_adopt(self) -> None:
        self.use_test_parent()
        _ = write_registry(self.root / "conf/models.conf", {"roles": {"worker.review": "claude:opus:xhigh"}})
        self.world.interrupt = "agent"
        name = "i1716-fixture-interrupted-reviewer"
        _ = self.start(name, "review")
        self.assertEqual(len(self.world.launches), 1)
        pane = "w1:p1"
        pid, _, arguments = self.world.foreground[pane]
        process = self.world.processes[pid]
        entry = pane_launch.launch(pane, process.current_identity, str(self.root), process.environment,
                                   [*arguments, "--name", name])
        pane_launch.write(pane_launch.record_directory() / f"{self.world.session}.json", entry)
        environment_file = self.world.process_root / str(pid) / "environ"
        original_environment = environment_file.read_text()
        registered = process.environment["CLAUDE_CONFIG_DIR"]
        custom = self.root / "custom" / Path(registered).name
        custom.mkdir(parents=True)
        process.environment["CLAUDE_CONFIG_DIR"] = str(custom)
        write_text_atomic(environment_file, original_environment.replace(
            f"CLAUDE_CONFIG_DIR={registered}\0", f"CLAUDE_CONFIG_DIR={custom}\0"))
        with patch.object(worker_admission, "publish", wraps=worker_admission.publish) as publish:
            wrong_home = self.start(name, "review")
            publish.assert_not_called()
        assert isinstance(wrong_home, worker_panes.StartRefused), wrong_home
        self.assertIn("uses another home", wrong_home.detail)
        process.environment["CLAUDE_CONFIG_DIR"] = registered
        write_text_atomic(environment_file, original_environment)
        groups = fixture_groups_file(self.root / "home")
        selections = cast(dict[str, object], json.loads(groups.read_text()))
        _ = selections.pop("test")
        _ = groups.write_text(json.dumps(selections))
        with patch.object(worker_admission, "publish", wraps=worker_admission.publish) as publish:
            result = self.start(name, "review")
            publish.assert_not_called()
        assert isinstance(result, worker_panes.StartRefused), result
        self.assertIn("missing", result.detail)
        self.assertIn("test account", result.detail)
        self.assertEqual(len(self.world.launches), 1)
        self.assertEqual(staff.snapshot().find(kind="test_worker", parent=self.parent.id), [])

    def test_start_rerun_after_row_write_retains_the_published_native_row(self) -> None:
        publish = staff.ensure_worker

        def interrupted(identity: staff.StaffId, name: str, parent: staff.StaffId) -> staff.StaffRow:
            _ = publish(identity, name, parent)
            raise OSError("interrupted after row write")

        with patch.object(staff, "ensure_worker", side_effect=interrupted):
            _ = self.start()
        rows = staff.snapshot().find(kind="worker", parent=self.parent.id)
        self.assertEqual(len(rows), 1)
        result = self.start()
        self.assertIsInstance(result, worker_panes.OpenWorker)
        assert isinstance(result, worker_panes.OpenWorker)
        self.assertEqual(result.row, replace(rows[0], role=staff.KnownWorkerRole("impl")))
        self.assertEqual(staff.by_id(rows[0].id), result.row)
        self.assertEqual(len(self.world.launches), 1)

    def test_concurrent_starts_publish_one_row_and_one_pane(self) -> None:
        with ThreadPoolExecutor(max_workers=2) as callers:
            results = list(callers.map(self.start, ("shared", "shared")))
        self.assertTrue(all(isinstance(result, worker_panes.OpenWorker) for result in results), results)
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(staff.snapshot().find(kind="worker", parent=self.parent.id)), 1)
        self.assertEqual(len(self.world.launches), 1)

    def test_close_rerun_after_pane_close_before_layout_matches_one_clean_close(self) -> None:
        row = self.worker()
        self.world.add(row, "w1:p1", live=False)
        siblings = [self.worker("sibling-" + str(index)) for index in range(3)]
        for index, sibling in enumerate(siblings, 2):
            self.world.add(sibling, "w1:p" + str(index))
        request = self.world.socket_request
        failed = False

        def interrupt(method: str, **params: object) -> dict[str, object]:
            nonlocal failed
            if method == "layout.export" and not failed:
                failed = True
                raise OSError("interrupted after pane close")
            return request(method, **params)

        with patch.object(self.world, "socket_request", side_effect=interrupt):
            with self.assertRaises(OSError):
                _ = worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name))
        result = worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name))
        self.assertIsInstance(result, worker_panes.Closed)
        self.assertEqual(self.world.closed, [("w1:p1", "terminal-w1:p1")])
        self.assertEqual(self.world.ratios["w1:p2"], 1 / 3)
        changes = self.world.layout_changes.copy()
        locations = {key: dict(value) for key, value in self.world.locations.items()}
        _ = worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name))
        self.assertEqual(self.world.layout_changes, changes)
        self.assertEqual(self.world.locations, locations)

    def test_active_dispatch_role_change_keeps_every_file_and_process(self) -> None:
        result = self.start()
        assert isinstance(result, worker_panes.OpenWorker)
        self.dispatch(result.row, "impl")
        before = self.staff_state()
        with worker_panes.worker_lock(self.parent.id, staff.WorkerName.parse(result.row.name)):
            changed = self.start(role="review")
        self.assertIsInstance(changed, worker_panes.StartRefused)
        assert isinstance(changed, worker_panes.StartRefused)
        self.assertEqual(changed.reason, worker_panes.StartRefusal.BUSY_ROLE_CHANGE)
        self.assertIn("lock", changed.detail)
        self.assertEqual(self.staff_state(), before)
        self.assertEqual((len(self.world.launches), self.world.stops), (1, []))

    def test_same_role_keeps_a_hand_selected_model_after_a_registry_edit(self) -> None:
        result = self.start()
        assert isinstance(result, worker_panes.OpenWorker)
        self.dispatch(result.row, "impl")
        pid, kind, arguments = self.world.foreground[result.pane]
        changed = [*arguments, "--model", "hand-selected-model"]
        self.world.foreground[result.pane] = pid, kind, changed
        _ = write_registry(self.root / "conf/models.conf", {
            'roles': {'worker.implement': 'codex:gpt-test:low, claude:opus:high'},
        })
        self.assertEqual(self.start(), result)
        self.assertEqual((len(self.world.launches), self.world.stops), (1, []))

    def test_restore_without_a_dispatch_role_has_a_distinct_refusal(self) -> None:
        before = self.staff_state()
        result = self.start(role=worker_panes.WorkerRoleUnavailable("no saved dispatch role"))
        self.assertIsInstance(result, worker_panes.StartRefused)
        assert isinstance(result, worker_panes.StartRefused)
        self.assertEqual((result.reason, result.detail),
                         (worker_panes.StartRefusal.ROLE_UNAVAILABLE, "no saved dispatch role"))
        self.assertEqual(self.staff_state(), before)
        self.assertEqual(self.world.launches, [])

    def test_cli_refuses_an_unknown_role_and_the_old_design_roles(self) -> None:
        for role in ("missing-role", "astra-designer", "astra-reviewer"):
            with self.subTest(role=role), redirect_stderr(io.StringIO()) as errors:
                with self.assertRaises(SystemExit) as stopped:
                    _ = worker_panes.main(["start-or-resume", "new", "--role", role])
                self.assertEqual(stopped.exception.code, 2)
                self.assertIn(f"argument --role: invalid choice: '{role}'", errors.getvalue())
        self.assertEqual(self.world.launches, [])

    def test_worker_caller_cannot_admit_another_worker(self) -> None:
        row = self.worker()
        with patch.dict(os.environ, {"CODEX_THREAD_ID": row.current_session}):
            code, _, errors = self.command("start-or-resume", "new", "--role", "impl")
        self.assertEqual(code, worker_panes.ExitCode.REFUSED)
        self.assertIn("caller", errors)
        self.assertEqual(self.world.launches, [])

    def test_no_worker_mode_cli_starts_no_worker(self) -> None:
        test_holds.write_holds_config(self.root / "conf")
        until = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=1)
        hold_reason = f'a hold of nate is in force until {until.isoformat()}: "{test_holds.WORKER_HOLD_QUOTE}"; no worker starts'
        for no_worker_mode, reason in ((True, quota_state.NO_WORKER_START), (False, hold_reason)):
            with (self.subTest(reason=reason), patch.dict(os.environ, {"CODEX_THREAD_ID": self.parent.current_session}),
                  patch.object(quota_state, "no_worker_mode", return_value=no_worker_mode)):
                if not no_worker_mode:
                    added = test_holds.add_fixture_hold("workers", self.root / "source.jsonl", until)
                    self.assertEqual(added.returncode, 0, added.stdout + added.stderr)
                code, output, errors = self.command("start-or-resume", "new", "--role", "impl")
                self.assertEqual((code, output, errors),
                                 (worker_panes.ExitCode.REFUSED, "", f"worker_panes.py: {reason}\n"))
                self.assertEqual(self.world.launches, [])

    def test_showrunner_can_start_a_worker(self) -> None:
        main, integration, run = (self.root / name for name in ("main", "integration", "review-run"))
        for directory in (main, integration, run):
            directory.mkdir()
        doc = main / "production-live.md"
        paths = EnrolledPaths(main=main, live_doc=doc, log=main / "LOG.md", notes=main / "notes", integration=integration)
        legacy = fixture_member("showrunner", name="legacy-showrunner")
        enrolled = fixture_member("showrunner", name="enrolled-showrunner", doc=staff.LiveDoc("natedev", doc))
        self.world.foreground.clear()
        self.world.add(legacy, "w2:p0", workspace="w2", tab="w2:t0")
        self.world.add(enrolled, "w3:p0", workspace="w3", tab="w3:t0")
        assignments: tuple[tuple[staff.StaffRow, staff.WorkerRole, Literal["claude", "codex"]], ...] = (
            (legacy, "test", "codex"), (enrolled, "review", "claude"), (enrolled, "astra-reviewer", "codex"))
        with patch.object(worker_panes, "resolve_production_paths", return_value=paths):
            _ = staff.set_run(enrolled.id, staff.OpenRun(self.root))
            with self.subTest(run="recorded run contains both checkouts"):
                refused = worker_panes.start_or_resume(enrolled.id, staff.WorkerName.parse("review"), "review")
                self.assertIsInstance(refused, worker_panes.AdmissionRefused)
                self.assertEqual(self.world.launches, [])
            _ = staff.set_run(enrolled.id, staff.OpenRun(run))
            for owner, role, family in assignments:
                with self.subTest(owner=owner.name, role=role, family=family):
                    self.parent_id = owner.id
                    if owner.id == legacy.id:
                        with patch.dict(os.environ, {"CODEX_THREAD_ID": owner.current_session}):
                            code, _, errors = self.command("start-or-resume", "helper", "--role", role)
                        self.assertEqual(code, worker_panes.ExitCode.OK, errors)
                        self.assertEqual(len(staff.snapshot().find(kind="worker", parent=owner.id)), 1)
                        continue
                    selected = worker_panes.LaunchPolicy(models_registry.LaunchSettings(family, "fixture", "high", ""),
                                                         "read-only", "plan")
                    name = staff.WorkerName.parse(role)
                    opened = worker_panes.start_or_resume(self.parent.id, name, role, policy=selected)
                    self.assertIsInstance(opened, worker_panes.OpenWorker)
                    assert isinstance(opened, worker_panes.OpenWorker)
                    self.assertEqual(self.world.locations[opened.pane]["cwd"], str(main))
                    pid, backend, arguments = self.world.foreground[opened.pane]
                    if family == "claude":
                        self.assertEqual(arguments[arguments.index("--tools") + 1], "Read,Grep,Glob")
                        self.assertEqual(arguments[arguments.index("--permission-mode") + 1], "plan")
                    else:
                        self.assertEqual(arguments[arguments.index("--sandbox") + 1], "read-only")
                        self.assertEqual(arguments[arguments.index("--ask-for-approval") + 1], "never")
                        unsafe = arguments.copy()
                        unsafe[unsafe.index("--sandbox") + 1] = "danger-full-access"
                        self.world.foreground[opened.pane] = (pid, backend, unsafe)
                        result = worker_panes.start_or_resume(self.parent.id, name, role, policy=selected)
                        self.assertIsInstance(result, worker_panes.AdmissionRefused)
            self.assertEqual(len(self.world.launches), 3)
            self.assertEqual(len(staff.snapshot().find(kind="worker", parent=enrolled.id)), 2)

    def test_unusable_configuration_opens_no_split(self) -> None:
        config = self.root / "conf/direct.conf"
        original = config.read_text()
        for value in ("0.01", "0.99", "invalid"):
            with self.subTest(value=value):
                write_text_atomic(config, original.replace("worker_split_ratio=0.667", "worker_split_ratio=" + value))
                result = self.start()
                self.assertIsInstance(result, worker_panes.StartRefused)
                assert isinstance(result, worker_panes.StartRefused)
                self.assertEqual(result.reason, worker_panes.StartRefusal.INVALID_ROLE_CONFIGURATION)
                self.assertEqual(self.world.launches, [])

    def test_split_uses_the_range_from_configuration(self) -> None:
        path = self.root / "conf/direct.conf"
        write_text_atomic(path, path.read_text().replace("# range: 0.1..0.9\nworker_split_ratio=0.667",
                                                          "# range: 0.05..0.95\nworker_split_ratio=0.95"))
        result = self.start()
        self.assertIsInstance(result, worker_panes.OpenWorker)
        self.assertEqual(self.world.launches, [herdr.SplitPane("w1:p0", "right", 0.95, "unit-impl2")])

    def test_invalid_live_ratio_uses_the_committed_ratio_and_prints_a_warning(self) -> None:
        for arguments in (("init", "-q"), ("add", "conf/direct.conf"),
                          ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                           "commit", "-qm", "private configuration")):
            _ = subprocess.run(["git", "-C", str(self.root), *arguments], check=True, capture_output=True,
                               text=True, timeout=TEST_HANG_GUARD_SECS)
        write_text_atomic(self.root / "conf/direct.conf", "# range: 0.1..0.9\nworker_split_ratio=invalid\n")
        with redirect_stderr(io.StringIO()) as errors:
            result = self.start()
        self.assertIsInstance(result, worker_panes.OpenWorker)
        self.assertEqual(self.world.launches, [herdr.SplitPane("w1:p0", "right", 0.667, "unit-impl2")])
        self.assertIn("warning:", errors.getvalue())

    def test_invalid_registry_settings_are_reported_before_backend_creation(self) -> None:
        _ = write_registry(self.root / "conf/models.conf", {
            'roles': {'worker.implement': 'codex:missing:high, claude:opus:high'},
        })
        with patch.dict(os.environ, {"CODEX_THREAD_ID": self.parent.current_session}):
            code, output, errors = self.command("start-or-resume", "new", "--role", "impl")
        self.assertEqual((code, output), (worker_panes.ExitCode.REFUSED, ""))
        self.assertIn("invalid role configuration", errors)
        self.assertIn("missing", errors)
        self.assertEqual(self.world.launches, [])

    def test_launch_environment_matches_the_policy_family_for_typed_accounts(self) -> None:
        codex = accounts.CodexWorkersAccount("codex", self.root / ".codex")
        claude = accounts.NamedAccount("claude", self.root / ".claude")
        configured_codex = accounts.CodexWorkersAccount("codex1", self.root / "configured-codex")
        configured_claude = accounts.NamedAccount("claude1", self.root / "configured-claude")
        for family in ("codex", "claude"):
            policy = worker_panes.worker_policy(models_registry.LaunchSettings(family, "fixture", "high", ""))
            for selection in (codex, claude):
                with (self.subTest(family=family, account=selection.label),
                      patch.object(accounts, "role_account", return_value=configured_codex) as codex_role,
                      patch.object(accounts, "account_for_unscoped_launch", return_value=configured_claude) as claude_role,
                      redirect_stderr(io.StringIO()) as errors):
                    result = worker_panes.launch_environment(policy, selection, resume=True)
                self.assertIsInstance(result, dict)
                assert isinstance(result, dict)
                selected_family = "codex" if isinstance(selection, accounts.CodexWorkersAccount) else "claude"
                matched = selected_family == family
                if family == "codex":
                    self.assertEqual(result["CODEX_HOME"], str(codex.home if matched else configured_codex.home))
                    self.assertNotIn("CLAUDE_CONFIG_DIR", result)
                else:
                    self.assertEqual(result["CLAUDE_CONFIG_DIR"], str(claude.dir if matched else configured_claude.dir))
                    self.assertNotIn("CODEX_HOME", result)
                self.assertEqual(errors.getvalue(), "" if matched else
                    f"anomaly: {selection.label}: account family {selected_family} does not match the {family} worker; "
                    + "using the configured account\n")
                if not matched and family == "codex":
                    codex_role.assert_called_once_with("workers")
                else:
                    codex_role.assert_not_called()
                if not matched and family == "claude":
                    claude_role.assert_called_once_with(os.environ, workers=True)
                else:
                    claude_role.assert_not_called()

    def test_typed_caller_account_selections_do_not_override_configured_launch_homes(self) -> None:
        _ = cast(object, self.enterContext(patch.dict(os.environ, claude_catalog_environment(
            self.root / "caller-claude", {"opus": "claude-opus-caller-fixture"}))))
        _ = claude_catalog_environment(Path.home() / ".claude2", {"opus": "claude-opus-selected-fixture"})
        for family in ("claude", "codex"):
            with self.subTest(family=family):
                _ = write_registry(self.root / "conf/models.conf", {
                    'roles': {'worker.implement': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:xhigh'},
                })
                row = self.worker("typed-" + family, family=family)
                pane = "w1:p-typed-" + family
                self.world.add(row, pane, live=False)
                destination = self.root / (".codex" if family == "codex" else ".claude")
                selected = (accounts.CodexWorkersAccount("codex", destination) if family == "codex" else
                            accounts.NamedAccount("claude", destination))
                with (patch.object(accounts, "configured_launch_account",
                                   wraps=accounts.configured_launch_account) as resolve,
                      patch.object(accounts, "prepare_claude_launch", wraps=accounts.prepare_claude_launch) as claude,
                      patch.object(herdr, "launch_prepared_agent", side_effect=self.world.launch_through_herdr)):
                    result = self.start(row.name, account=selected)
                self.assertIsInstance(result, worker_panes.OpenWorker)
                assert isinstance(result, worker_panes.OpenWorker)
                self.assertEqual(result.row.current_session, row.current_session)
                self.assertEqual(result.pane, pane)
                self.assertEqual(self.world.requests[-1][2]["CODEX_HOME" if family == "codex" else
                                                          "CLAUDE_CONFIG_DIR"],
                                 str(Path.home() / (".codex1" if family == "codex" else ".claude2")))
                if family == "claude":
                    arguments = self.world.requests[-1][1]
                    self.assertEqual(arguments[arguments.index("--model") + 1], "claude-opus-selected-fixture")
                resolve.assert_called_once()
                chosen = cast(member_launch.ConfiguredLaunch, resolve.call_args.args[0])
                self.assertEqual(chosen.account.tool, family)
                self.assertEqual(chosen.account.label, "codex1" if family == "codex" else "claude2")
                claude.assert_not_called()

    def test_each_family_resumes_on_destination_and_source_accounts_in_the_same_pane(self) -> None:
        for family in ("claude", "codex"):
            with self.subTest(family=family):
                _ = write_registry(self.root / "conf/models.conf", {
                    'roles': {'worker.implement': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:xhigh'},
                })
                row = self.worker("account-" + family, family=family)
                pane = "w1:p-" + family
                self.world.add(row, pane, live=False)
                closed_before = len(self.world.closed)
                for label in (family + "2", family + "1"):
                    target = self.root / label
                    with (role_map.supplied_role_map(self.account_route(label)),
                          patch.object(agent_accounts, "codex_account_home",
                                       return_value=agent_accounts.CodexHomeHoldingLogin(label, target, "fixture-login")),
                          patch.object(accounts, "account_directory_readiness", return_value=accounts.AccountDirectoryReady("fixture-login")),
                          patch.object(accounts, "prepare_claude_launch",
                                       return_value=accounts.PreparedAccount({"CLAUDE_CONFIG_DIR": str(target)}, frozenset()))):
                        result = self.start(row.name, account=worker_panes.DestinationWorkerAccount(label))
                    self.assertIsInstance(result, worker_panes.OpenWorker)
                    assert isinstance(result, worker_panes.OpenWorker)
                    self.assertEqual(result.row.current_session, row.current_session)
                    self.assertEqual(result.pane, pane)
                    self.assertEqual(result.terminal, "terminal-" + pane)
                    arguments, environment = self.world.requests[-1][1:]
                    self.assertIn(row.current_session, arguments)
                    self.assertEqual(environment["CODEX_HOME" if family == "codex" else "CLAUDE_CONFIG_DIR"], str(target))
                    self.assertNotIn("STAFF_ID", environment)
                    pane = result.pane
                    self.world.end_agent(pane)
                self.assertEqual(len(self.world.closed), closed_before)

    def test_completed_dispatch_can_change_policy_in_both_directions_without_changing_identity(self) -> None:
        result = self.start()
        assert isinstance(result, worker_panes.OpenWorker)
        first = result
        transitions: tuple[tuple[staff.WorkerRole, staff.WorkerRole, str], ...] = (
            ("impl", "review", "read-only"), ("review", "impl", "danger-full-access"))
        for old, requested, sandbox in transitions:
            with self.subTest(requested=requested):
                self.completed_dispatch(result.row, old)
                changed = self.start(role=requested)
                self.assertIsInstance(changed, worker_panes.OpenWorker)
                assert isinstance(changed, worker_panes.OpenWorker)
                self.assertEqual(changed.row, replace(first.row, role=staff.KnownWorkerRole(requested)))
                self.assertEqual(changed.terminal, result.terminal)
                arguments = self.world.requests[-1][1]
                self.assertEqual(arguments[arguments.index("--sandbox") + 1], sandbox)
                result = changed
        self.assertEqual(self.world.stops, [str(first.row.current_session)] * 2)
        self.assertEqual(self.world.closed, [])
        self.assertIn(first.pane, self.world.locations)

    def test_native_ids_with_equal_first_32_characters_close_only_the_selected_worker(self) -> None:
        selected = self.worker("selected", family="codex")
        sibling = self.worker("sibling", family="codex")
        selected = staff.update_current_session(selected.current_session, staff.native_id("11111111-1111-4111-8111-111111111111"))
        sibling = staff.update_current_session(sibling.current_session, staff.native_id("11111111-1111-4111-8111-111111112222"))
        fixture_session(selected.current_session, staff.CodexBackend(Path(os.environ["CODEX_HOME"])))
        fixture_session(sibling.current_session, staff.CodexBackend(Path(os.environ["CODEX_HOME"])))
        self.world.add(selected, "w1:p9", family="codex", label="changed")
        self.world.add(sibling, "w1:p2", family="codex")
        self.completed_dispatch(selected, "impl")
        result = worker_panes.close(self.parent.id, staff.WorkerName.parse(selected.name))
        self.assertIsInstance(result, worker_panes.Closed)
        self.assertEqual(self.world.stops, [])
        self.assertEqual(self.world.closed, [("w1:p9", "terminal-w1:p9")])
        self.assertEqual(set(self.world.locations), {"w1:p0", "w1:p2"})
        self.assertEqual(self.world.processes[self.world.foreground["w1:p2"][0]].current_identity, sibling.current_session)

    def test_busy_worker_close_closes_at_once(self) -> None:
        row = self.worker()
        self.world.add(row, "w1:p1")
        self.world.locations["w1:p1"]["agent_status"] = "working"
        self.completed_dispatch(row, "impl")
        before = self.staff_state()
        panes = deepcopy(self.world.locations)
        for name, found in (("absent", False), (row.name, True)):
            with self.subTest(name=name), patch.dict(os.environ, {"CODEX_THREAD_ID": self.parent.current_session}):
                code, output, errors = self.command("close", name)
                if not found:
                    self.assertEqual((code, output, errors),
                                     (worker_panes.ExitCode.REFUSED, "", f"no worker named {name}\n"))
                    self.assertEqual(self.staff_state(), before)
                    self.assertEqual(self.world.locations, panes)
                    self.assertEqual(self.world.closed, [])
                    self.assertEqual((self.world.stops, self.prompts()), ([], []))
                    continue
                self.assertEqual((code, errors), (worker_panes.ExitCode.OK, ""))
                self.assertEqual(self.staff_state(), before)
                self.assertEqual(self.world.closed, [("w1:p1", "terminal-w1:p1")])
                self.assertEqual((self.world.stops, self.prompts()), ([], []))

    def test_refused_pass_allows_a_stopped_close_and_a_role_change(self) -> None:
        _ = write_registry(self.root / "conf/models.conf", {
            'roles': {'worker.implement': 'claude:opus:high, codex:gpt-test:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high'},
        }, update=True)
        row = self.worker()
        self.world.add(row, "w1:p1", live=False)
        self.dispatch(row, "impl")
        path = self.root / "run/progress_history_state.json"
        write_text_atomic(path, path.read_text().replace('"active"', '"refused"'))
        observed = self.observation(row)
        assert isinstance(observed, worker_panes.StoppedWorker)
        result = worker_panes.can_close(observed)
        self.assertIsInstance(result, worker_panes.CloseAllowed)
        self.assertIsInstance(worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name)), worker_panes.Closed)
        self.assertEqual(self.world.closed, [("w1:p1", "terminal-w1:p1")])
        self.world.add(row, "w1:p1")
        pid, kind, _arguments = self.world.foreground["w1:p1"]
        policy = worker_panes.launch_policy("impl")
        self.world.foreground["w1:p1"] = pid, kind, [kind, *worker_panes.launch_arguments(policy, row.current_session, self.root)]
        changed = self.start(row.name, role="review")
        self.assertIsInstance(changed, worker_panes.OpenWorker)
        self.assertEqual(len(self.world.launches), 1)

    def test_close_rerun_after_agent_stop_closes_only_that_terminal_once(self) -> None:
        row = self.worker()
        sibling = self.worker("sibling")
        self.world.add(row, "w1:p1", live=False)
        self.world.add(sibling, "w1:p2")
        before = self.staff_state()
        first = worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name))
        self.assertIsInstance(first, worker_panes.Closed)
        repeated = worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name))
        self.assertIsInstance(repeated, worker_panes.Closed)
        self.assertEqual(self.world.closed, [("w1:p1", "terminal-w1:p1")])
        self.assertEqual(set(self.world.locations), {"w1:p0", "w1:p2"})
        self.assertEqual(self.staff_state(), before)
        self.assertEqual(self.world.stops, [])

    def test_close_checks_terminal_identity_without_a_foreground_check(self) -> None:
        for change in ("empty", "reused", "busy"):
            with self.subTest(change=change):
                row = self.worker(change)
                pane = "w1:p-" + change
                self.world.add(row, pane, live=False)
                if change == "empty":
                    self.world.locations[pane]["terminal_id"] = ""
                    self.assertFalse(self.world.close_terminal_pane(pane, ""))
                    self.assertEqual(self.world.closed, [])
                    self.assertIn(pane, self.world.locations)
                    continue
                read = self.world.pane_row

                def changed_pane(identity: str) -> pane_reader.PaneIdentity | pane_reader.NoPane:
                    if change == "reused":
                        self.world.locations[pane]["terminal_id"] = "replacement-terminal"
                    else:
                        self.world.foreground[pane] = (998598, "direnv", ["direnv", "export", "zsh"])
                    return read(identity)

                with (patch.object(self.world, "pane_row", side_effect=changed_pane),
                      patch.object(self.world, "pane_activity", side_effect=AssertionError("no activity check"))):
                    result = worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name))
                if change == "reused":
                    self.assertIsInstance(result, worker_panes.UncertainWorker)
                    self.assertEqual(self.world.closed, [])
                else:
                    self.assertIsInstance(result, worker_panes.Closed)
                    self.assertEqual(self.world.closed, [(pane, "terminal-" + pane)])
                self.world.locations = {"w1:p0": self.world.locations["w1:p0"]}
                self.world.foreground = {"w1:p0": self.world.foreground["w1:p0"]}

    def test_close_reports_a_pane_that_remains_and_keeps_its_launch_record(self) -> None:
        row = self.worker(family="codex")
        self.world.add(row, "w1:p1", family="codex")
        with (patch.object(self.world, "run", return_value=""),
              patch.object(worker_panes, "_retire_launch") as retire,
              redirect_stderr(io.StringIO()) as errors):
            result = worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name))
        self.assertIsInstance(result, worker_panes.UncertainWorker)
        assert isinstance(result, worker_panes.UncertainWorker)
        self.assertEqual(result.reason, "pane close is incomplete")
        self.assertIn("closure is pending", errors.getvalue())
        self.assertIn("w1:p1", self.world.locations)
        retire.assert_not_called()

    def test_stale_session_mark_does_not_prevent_proved_shell_recovery(self) -> None:
        row = self.worker(family="codex")
        self.world.add(row, "w1:p1", live=False)
        self.world.locations["w1:p1"]["agent_session"] = {"value": fixture_runtime_id("stale-mark")}
        observed = self.observation(row)
        self.assertIsInstance(observed, worker_panes.StoppedWorker)
        result = self.start()
        self.assertIsInstance(result, worker_panes.OpenWorker)
        assert isinstance(result, worker_panes.OpenWorker)
        self.assertEqual((result.row, result.pane, result.terminal),
                         (replace(row, role=staff.KnownWorkerRole("impl")), "w1:p1", "terminal-w1:p1"))
        self.assertEqual(self.world.launches, [herdr.ExistingPane("w1:p1", "terminal-w1:p1")])
        self.assertEqual(self.world.closed, [])

    def test_new_worker_split_follows_the_lowest_pane_after_close_and_resume(self) -> None:
        first = self.start("a")
        second = self.start("b")
        assert isinstance(first, worker_panes.OpenWorker)
        assert isinstance(second, worker_panes.OpenWorker)
        self.completed_dispatch(first.row, "impl")
        self.assertIsInstance(worker_panes.close(self.parent.id, staff.WorkerName.parse("a")), worker_panes.Closed)
        resumed = self.start("a")
        assert isinstance(resumed, worker_panes.OpenWorker)
        self.assertEqual(self.world.launches[-1], herdr.SplitPane(second.pane, "down", 0.667, "unit-a"))
        third = self.start("c")
        self.assertIsInstance(third, worker_panes.OpenWorker)
        self.assertEqual(self.world.launches[-1], herdr.SplitPane(resumed.pane, "down", 0.667, "unit-c"))
        self.assertEqual(self.world.closed, [(first.pane, first.terminal)])

    def test_layout_balances_each_split_in_a_nested_worker_column(self) -> None:
        for name, pane in (("a", "w1:p1"), ("b", "w1:p2"), ("c", "w1:p3")):
            self.world.add(self.worker(name), pane)
        self.world.layouts["w1:t1"] = {
            "type": "split", "direction": "right", "ratio": 0.667,
            "first": {"type": "pane", "pane_id": "w1:p0"},
            "second": {"type": "split", "direction": "down", "ratio": 0.5,
                       "first": {"type": "split", "direction": "down", "ratio": 0.8,
                                 "first": {"type": "pane", "pane_id": "w1:p1"},
                                 "second": {"type": "pane", "pane_id": "w1:p2"}},
                       "second": {"type": "pane", "pane_id": "w1:p3"}},
        }
        expected = deepcopy(self.world.layouts["w1:t1"])
        column = cast(dict[str, object], expected["second"])
        column["ratio"] = 2 / 3
        cast(dict[str, object], column["first"])["ratio"] = 1 / 2
        result = worker_panes.close(self.parent.id, staff.WorkerName.parse("absent"))
        self.assertIsInstance(result, worker_panes.Closed)
        self.assertEqual(self.world.layouts["w1:t1"], expected)
        self.assertEqual(self.world.closed, [])

    def test_open_waits_for_the_layout_slot_and_succeeds_if_it_stays_busy(self) -> None:
        self.assertIsInstance(self.start("first"), worker_panes.OpenWorker)
        tab = "w1:t1"
        key = sha256(f"layout:{self.world.session}:{tab}".encode()).hexdigest()
        slot = staff.record_path().parent / "rows" / f"{key}.lock"
        holder = {"pid": os.getpid(), "command": "close the previous worker"}
        config = self.root / "conf/direct.conf"
        settings = config.read_text()
        flock = fcntl.flock

        for name, releases, seconds in (("second", True, 1), ("third", False, 0.05)):
            with self.subTest(releases=releases), slot.open("wb", buffering=0) as held:
                write_text_atomic(config, settings.replace("worker_publish_lock_seconds=15",
                                                          f"worker_publish_lock_seconds={seconds}"))
                before = len(self.world.layout_changes)
                busy = False
                flock(held, fcntl.LOCK_EX)
                _ = held.write(json.dumps(holder).encode())

                def acquire(handle: int | worker_lifecycle.LockFileDescriptor, mode: int) -> None:
                    nonlocal busy
                    try:
                        flock(handle, mode)
                    except BlockingIOError:
                        if str(cast(object, getattr(handle, "name", ""))) == str(slot):
                            busy = True
                            if releases:
                                flock(held, fcntl.LOCK_UN)
                        raise

                with patch.object(fcntl, "flock", side_effect=acquire), redirect_stderr(io.StringIO()) as notes:
                    result = self.start(name)
                self.assertIsInstance(result, worker_panes.OpenWorker, notes.getvalue())
                self.assertTrue(busy)
                assert isinstance(result, worker_panes.OpenWorker)
                self.assertEqual(staff.by_id(result.row.id), result.row)
                self.assertIn(result.pane, self.world.locations)
                if releases:
                    self.assertGreater(len(self.world.layout_changes), before)
                    self.assertEqual(notes.getvalue(), "")
                else:
                    self.assertEqual(len(self.world.layout_changes), before)
                    self.assertEqual(notes.getvalue().splitlines(), [
                        f"herdr {self.world.session}:{tab}: skipped worker layout. "
                        + f"The slot holder is pid {os.getpid()}: close the previous worker.",
                    ])
        self.assertEqual(len(self.world.launches), 3)
        self.assertEqual(self.world.closed, [])

    def test_start_rerun_finishes_layout_after_a_failed_layout_read(self) -> None:
        for name in ("a", "b", "c"):
            self.assertIsInstance(self.start(name), worker_panes.OpenWorker)
        clean = deepcopy(self.world.layouts)
        row = next(row for row in staff.snapshot().find(kind="worker", parent=self.parent.id) if row.name == "c")
        self.completed_dispatch(row, "impl")
        self.assertIsInstance(worker_panes.close(self.parent.id, staff.WorkerName.parse("c")), worker_panes.Closed)
        request = self.world.socket_request
        interrupted = False

        def interrupt(method: str, **params: object) -> dict[str, object]:
            nonlocal interrupted
            if method == "layout.export" and len(self.world.launches) == 4 and not interrupted:
                interrupted = True
                raise OSError("interrupted before layout")
            return request(method, **params)

        with patch.object(self.world, "socket_request", side_effect=interrupt), redirect_stderr(io.StringIO()) as notes:
            opened = self.start("c")
        self.assertIsInstance(opened, worker_panes.OpenWorker)
        self.assertIn("interrupted before layout", notes.getvalue())
        started = self.observation(row)
        self.assertIsInstance(started, worker_panes.OpenWorker)
        assert isinstance(started, worker_panes.OpenWorker)
        column = cast(dict[str, object], clean["w1:t1"]["second"])
        bottom = cast(dict[str, object], column["second"])
        cast(dict[str, object], bottom["second"])["pane_id"] = started.pane
        result = self.start("c")
        self.assertIsInstance(result, worker_panes.OpenWorker)
        self.assertEqual(result, started)
        self.assertEqual(self.world.layouts, clean)
        self.assertEqual(len(self.world.launches), 4)

    def test_close_rerun_retires_the_record_after_confirmed_pane_closure(self) -> None:
        row = self.worker(family="codex")
        self.world.add(row, "w1:p1", live=False, family="codex")
        path = pane_launch.record_directory() / "agents.json"
        entry: pane_launch.PaneLaunch = {
            "kind": "codex", "pane_id": "w1:p1", "session_id": str(row.current_session),
            "config_dir": str(self.root / "codex"), "cwd": str(self.root), "name": row.name,
            "model": "gpt-test", "remote_control": False, "environment": {}, "flags_read": True,
            "written_at": "2026-11-05T00:00:00+00:00",
        }
        pane_launch.write(path, entry)
        with patch.object(pane_launch, "retire_launch", side_effect=OSError("interrupted before record retirement")):
            with self.assertRaises(OSError):
                _ = worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name))
        self.assertEqual(self.world.closed, [("w1:p1", "terminal-w1:p1")])
        self.assertEqual(list(pane_launch.read_valid_entries(path)), ["w1:p1"])
        result = worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name))
        self.assertIsInstance(result, worker_panes.Closed)
        self.assertEqual(pane_launch.read_valid_entries(path), {})
        self.assertEqual(self.world.closed, [("w1:p1", "terminal-w1:p1")])

    def test_lifecycle_commands_report_done_on_completion_and_rerun(self) -> None:
        with patch.dict(os.environ, {"CODEX_THREAD_ID": str(self.parent.current_session)}):
            self.assertEqual(self.command("start-or-resume", "a", "--role", "impl"), (0, "done\n", ""))
            self.assertEqual(self.command("start-or-resume", "a", "--role", "impl"), (0, "done\n", ""))
            row = next(row for row in staff.snapshot().find(kind="worker", parent=self.parent.id) if row.name == "a")
            self.completed_dispatch(row, "impl")
            self.assertEqual(self.command("close", "a"), (0, "done\n", ""))
            self.assertEqual(self.command("close", "a"), (0, "done\n", ""))
        self.assertEqual(len(self.world.launches), 1)
        self.assertEqual(self.world.closed, [("w1:p1", "terminal-w1:p1")])

    def test_unknown_process_and_structural_fault_do_not_block_an_unrelated_close(self) -> None:
        unknown, duplicate, stopped = self.worker("unknown"), self.worker("duplicate"), self.worker("stopped")
        self.world.add(unknown, "w1:p1")
        self.world.unknown["w1:p1"] = "unknown worker process"
        self.world.add(duplicate, "w1:p2")
        self.world.add(duplicate, "w2:p9", workspace="w2", tab="w2:t2")
        self.world.add(stopped, "w1:p3", live=False)
        result = worker_panes.close(self.parent.id, staff.WorkerName.parse(stopped.name))
        self.assertIsInstance(result, worker_panes.Closed)
        self.assertEqual(self.world.closed, [("w1:p3", "terminal-w1:p3")])
        self.assertEqual(set(self.world.locations), {"w1:p0", "w1:p1", "w1:p2", "w2:p9"})

    def test_account_move_closes_idle_panes_and_resumes_busy_workers_without_an_active_dispatch(self) -> None:
        from scripts.accounts import pane_moves, moves
        from scripts.agents import stop_results

        self.write_test_route(self.root / "home", codex="codex9")
        run = self.run_state()
        for family in ("codex", "claude"):
            _ = write_registry(self.root / "conf/models.conf", {
                'roles': {'worker.implement': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:xhigh'},
            })
            for live, busy, passed in ((False, False, "none"), (True, False, "none"), (True, True, "none"),
                                       (True, False, "stale active"), (True, False, "completed")):
                with self.subTest(family=family, live=live, busy=busy, passed=passed):
                    if family == "codex":
                        self.select_codex_account("codex1")
                    name = f"move-{family}-{live}-{busy}-{passed.replace(' ', '-')}"
                    if live:
                        opened = self.start(name)
                        assert isinstance(opened, worker_panes.OpenWorker)
                        row, pane = opened.row, opened.pane
                        self.world.record(row, pane, family)
                    else:
                        row = self.worker(name, family=family)
                        pane = "w1:p-" + name
                        self.world.add(row, pane, live=False, family=family)
                    if not live:
                        row = staff.set_worker_role(row.id, staff.KnownWorkerRole("impl"))
                    self.assertEqual(row.role, staff.KnownWorkerRole("impl"))
                    if busy:
                        self.world.locations[pane]["agent_status"] = "working"
                    if passed == "stale active":
                        self.dispatch(row, "impl")
                        path = run / "progress_history_state.json"
                        state = cast(dict[str, object], json.loads(path.read_text()))
                        cast(dict[str, dict[str, object]], state["pass"])[name]["launcher_command"] = ["assign.sh"]
                        write_text_atomic(path, json.dumps(state))
                    elif passed == "completed":
                        self.completed_dispatch(row, "impl")
                    target = self.root / (family + "2")
                    move = pane_moves.WorkerMove(row, self.parent.id, family, family + "2", "", run, self.world)
                    common = moves.MoveCommon(at="2026-11-09T00:00:00+00:00", tool=family,
                                               subject=row.id, move_id=name)
                    prompts = self.prompts()
                    launches = list(self.world.launches)
                    closed = list(self.world.closed)
                    if family == "codex":
                        self.select_codex_account("codex2")
                    with (patch.object(pane_moves, "_request", return_value=common) as request,
                          patch.object(pane_moves, "_confirm") as confirm,
                          patch.object(pane_moves, "_source_account", return_value=family + "1"),
                          patch.object(stop_resume, "running_on_account",
                                       return_value=stop_results.ClaudeUp(row.id, pane, family + "1")),
                          patch.object(agent_accounts, "codex_account_home",
                                       return_value=agent_accounts.CodexHomeHoldingLogin("codex2", target, "fixture-login")),
                          patch.object(accounts, "account_directory_readiness", return_value=accounts.AccountDirectoryReady("fixture-login")),
                          patch.object(accounts, "prepare_claude_launch",
                                       return_value=accounts.PreparedAccount({"CLAUDE_CONFIG_DIR": str(target)}, frozenset())),
                          patch.object(worker_panes, "close", wraps=worker_panes.close) as close,
                          patch.object(self.world, "close_tab_confirmed", side_effect=AssertionError("no close check")),
                          patch.object(self.world, "pane_activity", side_effect=AssertionError("no activity check"))):
                        if passed != "none":
                            self.assertIsInstance(pane_moves.preview_worker(row, staff.snapshot(), family + "2", "", run),
                                                  accounts.IdleWorkerPaneClose)
                        result = pane_moves.move_worker(row, staff.snapshot(), family + "2", "", run)
                    if busy:
                        self.assertIsInstance(result, stop_results.ClaudeUp)
                        assert isinstance(result, stop_results.ClaudeUp)
                        self.assertEqual(result.pane_id, pane)
                        self.assertEqual(self.world.launches, [*launches, herdr.ExistingPane(pane, "terminal-" + pane)])
                        self.assertEqual(self.world.requests[-1][2]["CODEX_HOME" if family == "codex" else "CLAUDE_CONFIG_DIR"], str(target))
                        confirm.assert_called_once_with(move, common)
                        close.assert_not_called()
                        self.assertEqual(self.world.closed, closed)
                    else:
                        self.assertEqual(result, accounts.SessionIdlePaneClosed(row.id))
                        self.assertEqual(self.world.launches, launches)
                        request.assert_not_called()
                        confirm.assert_not_called()
                        close.assert_called_once()
                        self.assertIsInstance(cast(object, close.call_args.kwargs["lock"]), worker_panes.WorkerLockHold)
                        self.assertEqual(self.world.closed, [*closed, (pane, "terminal-" + pane)])
                        self.assertNotIn(pane, self.world.locations)
                        self.assertEqual(staff.by_id(row.id), row)
                    self.assertEqual(self.prompts(), prompts)

    def test_account_move_keeps_the_worker_family_when_the_role_family_changes(self) -> None:
        from scripts.accounts import pane_moves, moves
        from scripts.agents import stop_results

        self.write_test_route(self.root / "home", codex="codex9")
        run = self.run_state()
        cases: tuple[tuple[Literal["claude", "codex"], Literal["claude", "codex"], bool], ...] = (
            ("codex", "claude", False), ("claude", "codex", False), ("claude", "codex", True))
        for family, other, approved in cases:
            with self.subTest(family=family, approved=approved):
                if family == "codex":
                    self.select_codex_account("codex1")
                _ = write_registry(self.root / "conf/models.conf", {
                    'roles': {'worker.implement': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:xhigh'},
                })
                name = "keep-approved-" + family if approved else "keep-" + family
                opened = self.start(name)
                assert isinstance(opened, worker_panes.OpenWorker)
                row, pane = opened.row, opened.pane
                self.world.record(row, pane, family)
                self.world.locations[pane]["agent_status"] = "working"
                _ = write_registry(self.root / "conf/models.conf", {
                    'roles': {'worker.implement': 'claude:opus:high, codex:gpt-test:high' if other == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high' if other == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high' if other == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high' if other == 'claude' else 'codex:gpt-test:high, claude:opus:xhigh'},
                })
                if approved:
                    _ = write_registry(self.root / "conf/models.conf",
                                       {'roles': {'worker.implement': 'codex:gpt-test:high'}}, update=True)
                target = self.root / (family + "2")
                common = moves.MoveCommon(at="2026-11-13T21:21:24+00:00", tool=family, subject=row.id, move_id=row.name)
                if family == "codex":
                    self.select_codex_account("codex2")
                with (patch.object(pane_moves, "_request", return_value=common),
                      patch.object(pane_moves, "_confirm"),
                      patch.object(stop_resume, "running_on_account",
                                   return_value=stop_results.ClaudeUp(row.id, pane, family + "1")),
                      patch.object(agent_accounts, "codex_account_home",
                                   return_value=agent_accounts.CodexHomeHoldingLogin("codex2", target, "fixture-login")),
                      patch.object(accounts, "account_directory_readiness", return_value=accounts.AccountDirectoryReady("fixture-login")),
                      patch.object(accounts, "prepare_claude_launch",
                                   return_value=accounts.PreparedAccount({"CLAUDE_CONFIG_DIR": str(target)}, frozenset()))):
                    result = pane_moves.move_worker(row, staff.snapshot(), family + "2", "", run)
                self.assertIsInstance(result, stop_results.ClaudeUp)
                arguments, environment = self.world.requests[-1][1:]
                self.assertIn(str(row.current_session), arguments)
                self.assertIn("--sandbox" if family == "codex" else "--permission-mode", arguments)
                self.assertEqual(arguments[arguments.index("--model") + 1],
                                 models_registry.launch_settings("direct", "impl", family).model)
                self.assertEqual(environment["CODEX_HOME" if family == "codex" else "CLAUDE_CONFIG_DIR"], str(target))
                self.assertEqual(environment.get("CARGO_BERTH_SESSION_ID"), work_name.legacy_work_name(self.parent.current_session, "earlier"))

    @staticmethod
    def select_codex_account(label: str) -> None:
        role_map.write_role_map(role_map.RoleMapChange("workers", label, "fixture selection",
                                                      datetime.now(timezone.utc).isoformat()))

    def test_account_move_to_the_current_account_does_nothing(self) -> None:
        from scripts.accounts import pane_moves

        run = self.run_state()
        for family in ("codex", "claude"):
            with self.subTest(family=family):
                row = self.worker("same-" + family, family=family)
                pane = "w1:p-same-" + family
                self.world.add(row, pane, live=False, family=family)
                row = staff.set_worker_role(row.id, staff.KnownWorkerRole("impl"))
                launches, closed, stops = list(self.world.launches), list(self.world.closed), list(self.world.stops)
                with patch.object(pane_moves, "_source_account", return_value=family + "2"):
                    result = pane_moves.move_worker(row, staff.snapshot(), family + "2", "", run)
                self.assertEqual(result, accounts.SessionMoveRefused(row.id, f"already on {family}2", 0))
                self.assertEqual((self.world.launches, self.world.closed, self.world.stops), (launches, closed, stops))
                self.assertIn(pane, self.world.locations)

    def test_kept_settings_read_the_model_a_saved_launch_passed(self) -> None:
        configured = models_registry.LaunchSettings("codex", "configured", "low", "fast")
        for arguments, expected in (
                (["resume", "id", "--model", "gpt-6.1-sol", "--sandbox", "danger-full-access", "-c", 'model_reasoning_effort="high"'],
                 models_registry.LaunchSettings("codex", "gpt-6.1-sol", "high", "")),
                (["resume", "id", "--model", "gpt-6.1-sol", "-c", 'model_reasoning_effort="xhigh"', "-c", 'service_tier="flex"'],
                 models_registry.LaunchSettings("codex", "gpt-6.1-sol", "xhigh", "flex")),
                (["--resume", "id", "--model", "opus", "--effort", "max"], models_registry.LaunchSettings("codex", "opus", "max", "")),
                (["resume", "id", "-mgpt-6.2-sol", "-cmodel_reasoning_effort=medium"],
                 models_registry.LaunchSettings("codex", "gpt-6.2-sol", "medium", "")),
                (["resume", "id"], configured)):
            with self.subTest(arguments=arguments):
                self.assertEqual(worker_panes.kept_settings(configured, arguments), expected)

    def test_account_readiness_failure_keeps_the_stopped_terminal(self) -> None:
        row = self.worker(family="codex")
        self.world.add(row, "w1:p1", live=False)
        with (role_map.supplied_role_map(replace(role_map.read_role_map(), workers="codex2")),
              patch.object(agent_accounts, "codex_account_home",
                           return_value=agent_accounts.CodexSetupHome("codex2", self.root / "codex2"))):
            result = self.start(account=worker_panes.DestinationWorkerAccount("codex2"))
        self.assertIsInstance(result, worker_panes.StartRefused)
        assert isinstance(result, worker_panes.StartRefused)
        self.assertEqual(result.reason, worker_panes.StartRefusal.ACCOUNT_UNAVAILABLE)
        self.assertEqual((self.world.launches, self.world.closed, self.world.stops), ([], [], []))

    def test_busy_unpublished_recovery_pane_is_refused_and_kept(self) -> None:
        showrunner = fixture_member("showrunner", name="foreign-showrunner")
        foreign = fixture_member("unit", name="foreign", parent=showrunner.id)
        self.world.add(foreign, "w1:p1", label="impl2")
        result = self.start()
        self.assertIsInstance(result, worker_panes.StartRefused)
        assert isinstance(result, worker_panes.StartRefused)
        self.assertEqual(result.reason, worker_panes.StartRefusal.PANE_NOT_AT_SHELL)
        self.assertEqual((self.world.launches, self.world.closed, self.world.stops), ([], [], []))

    def test_observe_uses_current_session_after_label_and_workspace_change(self) -> None:
        row = self.worker()
        stopped = self.worker("stopped")
        self.world.add(row, "w2:p9", label="changed-label", workspace="w2", tab="w2:t2")
        self.world.add(stopped, "w1:p1", live=False)
        path = pane_launch.record_directory() / "agents.json"
        original = path.read_bytes()
        for record_state in ("valid", "malformed", "unreadable"):
            with self.subTest(record_state=record_state):
                if record_state == "malformed":
                    _ = path.write_text("{")
                elif record_state == "unreadable":
                    path.unlink()
                    path.mkdir()
                self.world.process_reads.clear()
                observed = self.observation(row)
                self.assertIsInstance(observed, worker_panes.OpenWorker)
                assert isinstance(observed, worker_panes.OpenWorker)
                self.assertEqual((observed.row, observed.pane, observed.terminal, observed.status),
                                 (row, "w2:p9", "terminal-w2:p9", herdr.AgentStatus.IDLE))
                self.assertEqual(self.world.process_reads.count("w2:p9"), 1)
                selected = worker_panes.observe_worker(self.parent.id, row, staff.snapshot())
                self.assertEqual(selected, observed)
                recovery = self.observation(stopped)
                selected_recovery = worker_panes.observe_worker(self.parent.id, stopped, staff.snapshot())
                self.assertEqual(selected_recovery, recovery)
                if record_state == "valid":
                    self.assertEqual(recovery, worker_panes.StoppedWorker(stopped, "w1:p1", "terminal-w1:p1"))
                else:
                    self.assertIsInstance(recovery, worker_panes.UncertainWorker)
                    assert isinstance(recovery, worker_panes.UncertainWorker)
                    self.assertIn("launch records are unavailable", recovery.reason)
                    self.assertIn("agents.json", recovery.reason)
                self.assertEqual(self.world.closed, [])
                if path.is_dir():
                    path.rmdir()
                _ = path.write_bytes(original)

        for recovery_owner in ("worker", "foreign", "first turn done"):
            with self.subTest(recovery_owner=recovery_owner):
                if recovery_owner == "first turn done":
                    started = self.start("fresh-stopped", "review")
                    self.assertIsInstance(started, worker_panes.OpenWorker)
                    assert isinstance(started, worker_panes.OpenWorker)
                    _ = self.world.stop(started.row, self.world)
                    self.assertEqual(self.observation(started.row),
                                     worker_panes.StoppedWorker(started.row, started.pane, started.terminal))
                    self.assertEqual(self.world.closed, [])
                    continue
                stopped = self.worker("recovery-" + recovery_owner, family="codex")
                foreign = self.worker("foreign-" + recovery_owner, family="codex")
                pane = "w1:p3" if recovery_owner == "worker" else "w1:p4"
                self.world.add(stopped, pane, live=False, family="codex",
                               label=foreign.name if recovery_owner == "worker" else stopped.name)
                self.world.record(stopped if recovery_owner == "worker" else foreign, pane, "codex")
                observed = self.observation(stopped)
                if recovery_owner == "worker":
                    self.assertEqual(observed, worker_panes.StoppedWorker(stopped, pane, "terminal-" + pane))
                else:
                    self.assertEqual(observed, worker_panes.ClosedWorker(stopped))
                started = self.start(stopped.name)
                self.assertIsInstance(started, worker_panes.OpenWorker)
                assert isinstance(started, worker_panes.OpenWorker)
                if recovery_owner == "worker":
                    self.assertEqual(self.world.launches[-1], herdr.ExistingPane(pane, "terminal-" + pane))
                    self.assertEqual(started.pane, pane)
                else:
                    self.assertIsInstance(self.world.launches[-1], herdr.SplitPane)
                    self.assertNotEqual(started.pane, pane)
                    self.assertNotIn(pane, self.world.foreground)
                self.assertEqual(self.world.closed, [])

        for family in ("claude", "codex"):
            with self.subTest(stale_record=family):
                missing = self.worker("stale-" + family, family=family)
                foreign = fixture_member("unit", name="foreign-" + family, parent=self.parent.parent,
                                         runtime_id=fixture_runtime_id("foreign-" + family))
                pane = "w1:stale-" + family
                self.world.add(foreign, pane, family=family)
                self.world.record(missing, pane, family)
                self.assertEqual(self.observation(missing), worker_panes.ClosedWorker(missing))
                self.assertEqual(self.world.closed, [])


    def test_a_former_native_identity_does_not_prove_the_current_worker_live(self) -> None:
        row = self.worker()
        self.world.add(row, "w1:p1")
        self.world.activate(row.id, "w1:p1", "claude")
        observed = self.observation(row)
        self.assertIsInstance(observed, worker_panes.StoppedWorker)
        self.assertEqual(self.world.commands, [])

    def test_labelled_shell_is_stopped_and_an_absent_pane_is_closed(self) -> None:
        stopped = self.worker("stopped")
        closed = self.worker("closed")
        review = self.worker("review")
        sibling = self.worker(worker_panes.agent_name(self.parent, "review"))
        self.world.add(stopped, "w1:p1", live=False)
        self.world.add(sibling, "w1:p2")
        found = {item.row.id: item for item in worker_panes.observe(self.parent.id, staff.snapshot())}
        self.assertIsInstance(found[stopped.id], worker_panes.StoppedWorker)
        self.assertIsInstance(found[closed.id], worker_panes.ClosedWorker)
        self.assertIsInstance(found[review.id], worker_panes.ClosedWorker)
        self.assertIsInstance(found[sibling.id], worker_panes.OpenWorker)
        self.assertEqual(self.world.commands, [])

    def test_duplicate_native_identity_leaves_the_worker_uncertain(self) -> None:
        row = self.worker()
        self.world.add(row, "w1:p1")
        self.world.add(row, "w2:p9", workspace="w2", tab="w2:t2")
        observed = self.observation(row)
        self.assertIsInstance(observed, worker_panes.UncertainWorker)
        self.assertEqual(self.world.closed, [])

    def test_missing_terminal_never_opens_a_replacement(self) -> None:
        row = self.worker()
        self.world.add(row, "w1:p1")
        self.world.locations["w1:p1"]["terminal_id"] = ""
        result = worker_panes.start_or_resume(self.parent.id, staff.WorkerName.parse(row.name), "impl")
        self.assertIsInstance(result, worker_panes.UncertainWorker)
        self.assertEqual((self.world.launches, self.world.stops, self.world.closed), ([], [], []))

    def test_unknown_process_evidence_keeps_its_location_and_one_named_note(self) -> None:
        row = self.worker()
        self.world.add(row, "w1:p1")
        self.world.unknown["w1:p1"] = "process permission denied"
        siblings = [self.worker("sibling2"), self.worker("sibling3")]
        for sibling in siblings:
            self.world.add(sibling, "w1:p" + sibling.name[-1])
        for several in (False, True):
            with self.subTest(several=several):
                before = self.world.process_reads.count("w1:p1")
                with herdr.pane_evidence_run(), redirect_stderr(io.StringIO()) as errors:
                    with herdr.observation_snapshot():
                        observed = self.observation(row)
                    if several:
                        record = staff.snapshot()
                        for sibling in siblings:
                            with herdr.observation_snapshot():
                                state = worker_panes.observe_worker(self.parent.id, sibling, record)
                                self.assertIsInstance(state, worker_panes.OpenWorker)
                                self.world.remember_row_tab(str(sibling.id), "w1:p" + sibling.name[-1])
                        self.world.save_layout(record=record)
                self.assertEqual(self.world.process_reads.count("w1:p1") - before, 1)
                self.assertIsInstance(observed, worker_panes.ProcessUnknownWorker)
                assert isinstance(observed, worker_panes.ProcessUnknownWorker)
                self.assertEqual((observed.pane, observed.terminal), ("w1:p1", "terminal-w1:p1"))
                self.assertIn("process permission denied", observed.reason)
                notes = errors.getvalue().splitlines()
                self.assertEqual(len(notes), 1, notes)
                self.assertIn("w1:p1", notes[0])
        with redirect_stderr(io.StringIO()):
            closed = worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name))
        self.assertIsInstance(closed, worker_panes.UncertainWorker)
        self.assertEqual(self.world.closed, [])
        self.assertIn("w1:p1", self.world.locations)

    def test_unknown_foreign_pane_does_not_hide_a_proved_worker(self) -> None:
        known = self.worker("known")
        absent = self.worker("absent")
        self.world.add(known, "w1:p1")
        self.world.add(self.parent, "w2:p9", live=False, label="foreign", workspace="w2", tab="w2:t2")
        self.world.unknown["w2:p9"] = "foreign process unreadable"
        found = {item.row.id: item for item in worker_panes.observe(self.parent.id, staff.snapshot())}
        self.assertIsInstance(found[known.id], worker_panes.OpenWorker)
        self.assertIsInstance(found[absent.id], worker_panes.ClosedWorker)
        self.assertEqual(self.world.commands, [])

    def test_failed_retitle_after_rename_keeps_unknown_worker_by_fixed_staff_id(self) -> None:
        row = self.worker("old-name")
        self.world.add(row, "w1:p1")
        with (patch.object(herdr.Herdr, "retitle_row", side_effect=herdr_types.HerdrFailure("fixture retitle failed")),
              redirect_stderr(io.StringIO())):
            renamed = staff.rename(row.id, "new-name")
        self.world.unknown["w1:p1"] = "process permission denied"
        with redirect_stderr(io.StringIO()) as errors:
            observed = self.observation(renamed)
        self.assertEqual(self.world.locations["w1:p1"]["label"], "old-name")
        self.assertEqual(observed, worker_panes.ProcessUnknownWorker(
            renamed, "w1:p1", "terminal-w1:p1", "process permission denied"))
        self.assertIn("pane evidence is unknown", errors.getvalue())
        with redirect_stderr(io.StringIO()):
            closed = worker_panes.close(self.parent.id, staff.WorkerName.parse(renamed.name))
        self.assertIsInstance(closed, worker_panes.UncertainWorker)
        self.assertEqual(self.world.closed, [])

    def test_codex_with_foreground_children_receives_the_detached_result_and_proves_sibling_absence(self) -> None:
        from scripts.message import send

        row = self.worker("impl", family="codex")
        absent = self.worker("review")
        pane = "w1:p1"
        self.world.add(row, pane, family="codex")
        self.world.locations[pane]["agent_session"] = {"value": row.current_session}
        pid = self.world.foreground[pane][0]
        child = pid + 100
        grandchild = child + 1
        process = self.world.processes[pid]
        self.world.processes[pid] = replace(process, identity=pane_reader.LaunchArgument(row.current_session))
        read = self.world.result
        record = staff.snapshot()
        body = "Detached run: fixture-run\nRun finished: fixture checks"
        fifo = self.root / "grandchild-stdin"
        os.mkfifo(fifo)
        for exiting in (False, True):
            with self.subTest(exiting=exiting):
                # The intermediate process is outside the reported foreground group.
                fake_unit_host.process(os.environ, child, pid, ["sh"], {})
                fake_unit_host.process(os.environ, grandchild, child, [] if exiting else ["python3"], {})
                child_process = self.world.process_root / str(grandchild)
                if exiting:
                    stat = child_process / "stat"
                    write_text_atomic(stat, stat.read_text().replace("(fixture) S", "(fixture) Z"))
                else:
                    stdin = child_process / "fd" / "0"
                    stdin.parent.mkdir()
                    stdin.symlink_to(fifo)

                def result(*args: str, deadline: float = math.inf) -> dict[str, object]:
                    reply = read(*args, deadline=deadline)
                    if args == ("pane", "process-info", "--pane", pane):
                        info = pane_reader.json_object(reply["process_info"], "fixture process info")
                        processes = pane_reader.json_items(info["foreground_processes"], "fixture foreground processes")
                        extra: dict[str, object] = {"pid": grandchild, "name": "python3"}
                        if not exiting:
                            extra["argv"] = ["python3", "fixture.py"]
                        info["foreground_processes"] = [extra, *processes]
                    return reply

                with (patch.object(self.world, "result", side_effect=result),
                      patch.object(self.world, "prompt", wraps=self.world.prompt) as prompt,
                      patch.object(send, "delivery_timeout", return_value=1.0),
                      patch.object(send, "_send", return_value=send.Result("sent", "fixture holder")) as holder,
                      redirect_stderr(io.StringIO()) as errors):
                    states = {state.row.id: state for state in worker_panes.observe(self.parent.id, record)}
                    delivery = send.deliver_worker_text(row, record, body, sender="detached-runs", timeout=1)

                self.assertIsInstance(states[row.id], worker_panes.OpenWorker)
                self.assertIsInstance(states[absent.id], worker_panes.ClosedWorker)
                self.assertNotIn("absence is unproved", errors.getvalue())
                self.assertIsInstance(delivery, send.PaneTextDelivered)
                prompt.assert_called_once_with(pane, body, target=row.current_session, proof=herdr.SubmitStarts(1000),
                                               on_submission=ANY)
                holder.assert_not_called()

    def test_codex_without_arguments_never_gives_its_pane_to_a_registered_claude_child(self) -> None:
        from scripts.message import send

        codex = self.worker("impl", family="codex")
        claude = self.worker("review")
        pane = "w1:p1"
        self.world.add(codex, pane, family="codex")
        self.world.locations[pane]["agent_session"] = {"value": codex.current_session}
        codex_pid = self.world.foreground[pane][0]
        claude_pid = codex_pid + 100
        arguments = ["claude", "--resume", claude.current_session]
        fake_unit_host.process(os.environ, claude_pid, codex_pid, arguments, {})
        self.world.processes[claude_pid] = pane_reader.NativeAgentProcess(
            pane_reader.EnvironmentThread(claude.current_session), "fixture-generation", {})
        read = self.world.result

        def result(*args: str, deadline: float = math.inf) -> dict[str, object]:
            reply = read(*args, deadline=deadline)
            if args == ("pane", "process-info", "--pane", pane):
                info = pane_reader.json_object(reply["process_info"], "fixture process info")
                info["foreground_processes"] = [{"pid": codex_pid, "name": "codex"},
                                                {"pid": claude_pid, "name": "claude", "argv": arguments}]
                (self.world.process_root / str(codex_pid) / "cmdline").unlink()
            return reply

        record = staff.snapshot()
        body = "Detached run: fixture-run\nRun finished: fixture checks"
        with (patch.object(self.world, "result", side_effect=result),
              patch.object(send, "delivery_timeout", return_value=1.0),
              patch.object(send, "_send", return_value=send.Result("sent", "fixture holder")) as holder,
              redirect_stderr(io.StringIO())):
            scan = self.world.scan_row_panes(record, [self.world.locations[pane]])
            delivery = send.deliver_worker_text(claude, record, body, sender="detached-runs", timeout=1)

        self.assertEqual(self.prompts(), [])
        self.assertNotIn(claude.id, scan.found)
        self.assertEqual(scan.unknown, [herdr.UnknownPane(
            pane, "w1:t1", "agent argv is unavailable: /proc read ENOENT. "
            + "Foreground programs are codex, claude")])
        self.assertEqual(delivery, send.Result("sent", "fixture holder"))
        holder.assert_called_once()
        options = cast(send.Options, holder.call_args.args[0])
        self.assertEqual(options.to, f"session:{self.parent.current_session}")
        self.assertTrue(send.body_text(options).endswith("\n" + body))

    def test_foreground_identity_readers_choose_codex_over_its_claude_child(self) -> None:
        codex = self.worker("impl", family="codex")
        claude = self.worker("review")
        pane = "w1:p1"
        self.world.add(codex, pane, family="codex")
        pid, _, codex_arguments = self.world.foreground[pane]
        child = pid + 100
        claude_arguments = ["claude", "--resume", claude.current_session]
        fake_unit_host.process(os.environ, pid, 1, codex_arguments, {})
        fake_unit_host.process(os.environ, child, pid, claude_arguments, {})
        self.world.processes[child] = pane_reader.NativeAgentProcess(
            pane_reader.EnvironmentThread(claude.current_session), "fixture-generation", {})
        location = self.world.locations[pane]
        terminal = str(location["terminal_id"])
        codex_process: dict[str, object] = {"pid": pid, "name": "codex", "argv": codex_arguments}
        child_process = {"pid": child, "name": "claude", "argv": claude_arguments}
        reply = {"process_info": {"shell_pid": pid - 1, "foreground_process_group_id": pid,
                                  "foreground_processes": [child_process, codex_process]}}
        with (patch.object(self.world, "result", return_value=reply),
              patch.object(self.world, "pane_row", return_value=location)):
            for source in ("herdr", "proc", "unavailable"):
                if source == "proc":
                    del codex_process["argv"]
                if source == "unavailable":
                    (self.world.process_root / str(pid) / "cmdline").unlink()
                with self.subTest(reader="pane_agent_process", source=source):
                    if source != "unavailable":
                        self.assertEqual(self.world.pane_agent_process(pane, terminal),
                                         herdr.AgentProcessIdentity(pid, 1))
                    else:
                        with self.assertRaisesRegex(herdr_types.HerdrFailure, "argv is unavailable.*ENOENT"):
                            _ = self.world.pane_agent_process(pane, terminal)
                with self.subTest(reader="retained launch", source=source):
                    if source != "unavailable":
                        self.assertEqual(pane_launch.native_sessions(self.world, location), {codex.current_session})
                    else:
                        with self.assertRaisesRegex(herdr_types.HerdrFailure, "argv is unavailable.*ENOENT"):
                            _ = pane_launch.native_sessions(self.world, location)

    def test_codex_result_checks_descendant_stdin_without_losing_pane_identity(self) -> None:
        from scripts.message import send

        row = self.worker("impl", family="codex")
        absent = self.worker("review")
        pane = "w1:p1"
        self.world.add(row, pane, family="codex")
        self.world.locations[pane]["agent_session"] = {"value": row.current_session}
        pid = self.world.foreground[pane][0]
        child = pid + 100
        shell = 999070
        self.world.shells[pane] = shell
        fake_unit_host.process(os.environ, shell, 1, ["sh"], {})
        shell_stat = self.world.process_root / str(shell) / "stat"
        fifo = self.root / "tool-stdin"
        os.mkfifo(fifo)
        body = "Detached run: fixture-run\nRun finished: fixture checks"
        read = self.world.result
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        terminal = Path(os.ttyname(slave))
        tty_device = terminal.stat().st_rdev
        leader, fields = shell_stat.read_text().rsplit(")", 1)
        columns = fields.split()
        columns[4] = str(tty_device)
        write_text_atomic(shell_stat, leader + ") " + " ".join(columns))

        for stdin, program, draft in (("tty", "editor", False), ("tty", "editor", True),
                                       ("unreadable", "editor", False), ("pipe", "claude", False),
                                       ("exited", "editor", False)):
            with self.subTest(stdin=stdin, draft=draft):
                fake_unit_host.process(os.environ, child, pid, [program, "private-argument"], {})
                fd = self.world.process_root / str(child) / "fd" / "0"
                fd.parent.mkdir(exist_ok=True)
                fd.unlink(missing_ok=True)
                if stdin == "exited":
                    child_stat = fd.parent.parent / "stat"
                    write_text_atomic(child_stat, child_stat.read_text().replace("(fixture) S", "(fixture) Z"))
                if stdin in ("tty", "pipe"):
                    fd.symlink_to(terminal if stdin == "tty" else fifo)

                def result(*args: str, deadline: float = math.inf) -> dict[str, object]:
                    reply = read(*args, deadline=deadline)
                    if args == ("pane", "process-info", "--pane", pane):
                        info = pane_reader.json_object(reply["process_info"], "fixture process info")
                        processes = pane_reader.json_items(info["foreground_processes"], "fixture foreground processes")
                        info["foreground_processes"] = [*processes,
                            {"pid": child, "name": program, "argv": [program, "private-argument"]}]
                    return reply

                def native(process: int, kind: str, reported: str = "") -> pane_reader.NativeAgentProcess:
                    if process == child:
                        raise pane_reader.NativeRegistryUnavailable("the Claude child has no session")
                    return self.world.native_process(process, kind, reported)

                record = staff.snapshot()
                self.world.commands.clear()
                with (patch.object(self.world, "result", side_effect=result),
                      patch.object(pane_reader, "native_process", side_effect=native),
                      patch.object(send, "delivery_timeout", return_value=1.0),
                      patch.object(send, "_send", return_value=send.Result("sent", "fixture holder")) as holder,
                      redirect_stderr(io.StringIO()) as errors, ExitStack() as fixture):
                    if draft:
                        _ = fixture.enter_context(patch.object(self.world, "composer",
                            return_value=herdr.ComposerInput("Keep this draft.")))
                    states = {state.row.id: state for state in worker_panes.observe(self.parent.id, record)}
                    delivery = send.deliver_worker_text(row, record, body, sender="detached-runs", timeout=1)

                self.assertIsInstance(states[row.id], worker_panes.OpenWorker)
                self.assertIsInstance(states[absent.id], worker_panes.ClosedWorker)
                self.assertEqual(errors.getvalue(), "")
                if stdin in ("pipe", "exited"):
                    self.assertIsInstance(delivery, send.PaneTextDelivered)
                    self.assertEqual(len(self.prompts()), 1)
                    self.assertEqual(self.prompts()[0][:3], ("agent", "prompt", pane))
                    self.assertIn(body, self.prompts()[0][3])
                    holder.assert_not_called()
                else:
                    self.assertEqual(self.prompts(), [])
                    self.assertEqual(delivery, send.Result("sent", "fixture holder"))
                    holder.assert_called_once()
                    options = cast(send.Options, holder.call_args.args[0])
                    self.assertEqual(options.to, f"session:{self.parent.current_session}")
                    reason = ("terminal held by editor" if stdin == "tty" else
                              "terminal may be held by editor because its stdin is unavailable")
                    self.assertEqual(send.body_text(options), f"Worker {row.name}: anomaly: {reason}\n{body}")

    def test_unknown_pane_in_the_parents_tab_leaves_an_absent_worker_uncertain(self) -> None:
        absent = self.worker("absent")
        self.world.add(self.parent, "w1:p9", live=False, label="foreign")
        self.world.unknown["w1:p9"] = "unreadable pane in the parent's tab"
        found = {item.row.id: item for item in worker_panes.observe(self.parent.id, staff.snapshot())}
        self.assertIsInstance(found[absent.id], worker_panes.UncertainWorker)

    def test_starting_pane_keeps_worker_absence_unproved_without_a_warning(self) -> None:
        from scripts.production import worker

        row = self.worker(family="codex")
        pane = "w1:p9"
        self.world.add(row, pane, live=False, family="codex", label="starting")
        self.world.activate(row.current_session, pane, "codex")
        pid = self.world.foreground[pane][0]
        process = self.world.processes[pid]
        self.world.processes[pid] = replace(process, identity=pane_reader.LaunchArgument(row.current_session))
        start = herdr._ForegroundStart(1, 90)  # pyright: ignore[reportPrivateUsage]
        with (patch.object(herdr, "_foreground_start", return_value=start),
              patch.object(herdr, "_pane_agent_start_limit", return_value=90),
              redirect_stderr(io.StringIO()) as errors):
            state = self.observation(row)
            self.assertEqual(state, worker_panes.UncertainWorker(
                row, f"{pane}: Codex has no current session identity; absence is unproved"))
            self.assertEqual(errors.getvalue(), "")

            with redirect_stderr(io.StringIO()) as direct:
                self.assertEqual(worker.restore(self.parent.id), worker.ExitCode.UNCERTAIN)
            self.assertEqual(len(direct.getvalue().splitlines()), 1)
            self.assertIn("Codex has no current session identity", direct.getvalue())

            self.world.add(self.parent, "w1:p8", live=False, label="unreadable")
            self.world.unknown["w1:p8"] = "process permission denied"
            self.assertIsInstance(self.observation(row), worker_panes.UncertainWorker)
            incomplete = self.observation(row)
            assert isinstance(incomplete, worker_panes.UncertainWorker)
            self.assertFalse(detached_runs.retry_pane_change(incomplete.reason, time.monotonic()))
            self.assertIn("pane evidence is unknown: process permission denied", errors.getvalue())
            self.assertIn("pane evidence is incomplete; absence is unproved", errors.getvalue())

            self.world.remove_pane("w1:p8")
            self.world.record(row, pane, family="codex")
            starting = self.observation(row)
            assert isinstance(starting, worker_panes.ProcessUnknownWorker)
            self.assertTrue(detached_runs.retry_pane_change(starting.reason, time.monotonic()))
            self.world.unknown[pane] = "process permission denied"
            with redirect_stderr(io.StringIO()) as unreadable:
                self.assertEqual(worker.restore(self.parent.id), worker.ExitCode.UNCERTAIN)
            self.assertEqual(unreadable.getvalue().count("process permission denied"), 1)
            del self.world.unknown[pane]

        self.world.processes[pid] = process
        with redirect_stderr(io.StringIO()) as errors:
            self.assertIsInstance(self.observation(row), worker_panes.OpenWorker)
        self.assertEqual(errors.getvalue(), "")

    def test_changing_foreground_keeps_worker_absence_unproved_without_a_warning(self) -> None:
        absent = self.worker("absent")
        pane = "w1:p9"
        self.world.add(self.parent, pane, live=False, label="changing")
        self.world.activate(self.parent.current_session, pane, "claude")
        pid = self.world.foreground[pane][0]
        self.world.foreground[pane] = (pid, "claude", [])
        read = self.world.result

        def result(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
            reply = read(*arguments, deadline=deadline)
            if arguments == ("pane", "process-info", "--pane", pane):
                _ = self.world.foreground.pop(pane, None)
            return reply

        with (patch.object(self.world, "result", side_effect=result), redirect_stderr(io.StringIO()) as errors):
            observed = self.observation(absent)
        self.assertIsInstance(observed, worker_panes.UncertainWorker)
        assert isinstance(observed, worker_panes.UncertainWorker)
        self.assertIn("absence is unproved", observed.reason)
        self.assertEqual(self.world.process_reads.count(pane), 2)
        self.assertEqual(errors.getvalue(), "")

    def test_unreadable_parent_pane_leaves_an_absent_worker_uncertain(self) -> None:
        absent = self.worker("absent")
        self.world.record(self.parent, "w1:p0")
        self.world.unknown["w1:p0"] = "unreadable parent pane"
        found = {item.row.id: item for item in worker_panes.observe(self.parent.id, staff.snapshot())}
        self.assertIsInstance(found[absent.id], worker_panes.UncertainWorker)

    def test_unrelated_unknown_pane_in_another_tab_allows_a_new_worker(self) -> None:
        self.world.add(self.parent, "w2:p9", live=False, label="foreign", workspace="w2", tab="w2:t2")
        self.world.unknown["w2:p9"] = "foreign process unreadable"
        with redirect_stderr(io.StringIO()) as errors:
            result = self.start()
        self.assertIsInstance(result, worker_panes.OpenWorker)
        assert isinstance(result, worker_panes.OpenWorker)
        self.assertEqual(self.world.locations[result.pane]["tab_id"], "w1:t1")
        self.assertIn("foreign process unreadable", errors.getvalue())

    def test_unreadable_pane_inventory_never_proves_absence(self) -> None:
        row = self.worker()
        self.world.unreadable = True
        self.assertIsInstance(self.observation(row), worker_panes.UncertainWorker)

    def test_close_excludes_another_staff_session_and_follows_its_own_session(self) -> None:
        row = self.worker()
        showrunner = fixture_member("showrunner", name="other-showrunner")
        other = fixture_member("unit", name="other", parent=showrunner.id)
        foreign = fixture_worker(row.name, other.id)
        self.world.add(foreign, "w1:p1", label=row.name)
        before = self.staff_state()
        with redirect_stderr(io.StringIO()):
            result = worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name))
        self.assertIsInstance(result, worker_panes.Closed)
        self.assertEqual(self.world.closed, [])
        self.world.add(row, "w1:p2", tab="w1:t5", label="changed")
        result = worker_panes.close(self.parent.id, staff.WorkerName.parse(row.name))
        self.assertIsInstance(result, worker_panes.Closed)
        self.assertEqual(self.staff_state(), before)
        self.assertEqual(self.world.closed, [("w1:p2", "terminal-w1:p2")])
        self.assertIn("w1:p1", self.world.locations)

    def test_codex_launch_thread_without_a_current_rollout_is_unknown(self) -> None:
        row = self.worker(family="codex")
        self.world.add(row, "w1:p1", family="codex")
        pid = self.world.foreground["w1:p1"][0]
        self.world.processes[pid] = pane_reader.NativeAgentProcess(pane_reader.LaunchArgument(row.current_session), "generation", {})
        result = worker_panes.start_or_resume(self.parent.id, staff.WorkerName.parse(row.name), "impl")
        self.assertIsInstance(result, worker_panes.ProcessUnknownWorker)
        self.assertEqual((self.world.launches, self.world.closed), ([], []))
