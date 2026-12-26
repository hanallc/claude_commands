"""Library specification tests using fake commands and a fake proc tree."""

from __future__ import annotations


import errno
import fcntl
import heapq
import json
from importlib import import_module
import io
import ctypes
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import os
import select
import signal
import subprocess
import shutil
import shlex
import math
import sys
import tempfile
import unittest
import time
from pathlib import Path
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.lib.script_envelope import script_prompt
from scripts.herdr import herdr_types
from types import SimpleNamespace
from typing import BinaryIO, Literal, NamedTuple, TextIO, cast, final, override
from unittest import mock
from uuid import UUID
from unittest.mock import Mock, call, patch


from scripts.accounts import accounts
from scripts.agents import member_launch, restart
from scripts.herdr import pane_reader, foreground_test_support, herdr, message_proof
from scripts.herdr import pane_launch, pane_starts
from scripts.herdr import fake_herdr
from scripts.message import codex_daemon
from scripts.herdr.fake_herdr import CommandResponse
from scripts.lib.agent_scope import agent_memory_properties, agents_slice
from scripts.lib.agent_scope_test_support import fake_current_scope, run_scope_preamble, split_scope_preamble
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib import agent_scope, installed_tools, models_registry, nix_env, operation_deadline, process_stop, session_folder, transcripts
from scripts.lib.conf_fixture import write_session_retries_fixture
from scripts.lib.shell_test_support import fixture_zsh_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import staff, fake_unit_host
from scripts.production.cli_fixture import process_boundary, process_boundary_for_case
from scripts.message import sessions, session_records
from scripts.message.codex_test_support import write_codex_account
from scripts.message.sessions_test_support import copy_session_modules
from scripts.production.staff_test_support import (
    StaffTestCase, create_staff_launch_claude_account, fixture_member, fixture_runtime_id, isolated_staff_file,
    unit_membership,
)
from scripts.whoami.note_file import NumberedAccountLabel
from scripts.herdr.missing_binary import MISSING_HERDR_BIN

GIT_BINARY = shutil.which("git") or "git"
BASH_BINARY = shutil.which("bash") or "bash"
PANE_STARTUP = str(Path(__file__).resolve().parents[1] / "lib/session_python_startup")
NATIVE_PROCESS_START = "Tue Nov  3 08:00:00 2026"
NATIVE_PROCESS_MICROSECONDS = 1793692800123456
DARWIN_BSD_INFO = pane_reader._DarwinProcessBSDInfo  # pyright: ignore[reportPrivateUsage]


@contextmanager
def native_process_commands(pid: int, *, generations: tuple[herdr.AgentProcessIdentity, ...] = ()) -> Generator[None]:
    """Supply private process facts for both platform readers."""
    program = pane_reader.run_program
    starts: dict[int, list[int | herdr.ProcessGenerationUnavailable]] = {}
    for identity in generations or (herdr.AgentProcessIdentity(pid, NATIVE_PROCESS_MICROSECONDS),):
        starts.setdefault(identity.pid, []).append(identity.start_ticks)

    def generation(observed_pid: int, flavor: int, argument: int, buffer: object, size: int) -> int:
        if observed_pid not in starts:
            raise AssertionError(f"unexpected process: {observed_pid}")
        if (flavor, argument, size) != (3, 0, ctypes.sizeof(DARWIN_BSD_INFO)):
            raise AssertionError(f"unexpected proc_pidinfo request: {flavor}, {argument}, {size}")
        readings = starts[observed_pid]
        started = readings.pop(0) if len(readings) > 1 else readings[0]
        if isinstance(started, herdr.ProcessGenerationUnavailable):
            return 0
        info = ctypes.cast(cast(ctypes.c_void_p, buffer), ctypes.POINTER(DARWIN_BSD_INFO)).contents
        info.pbi_pid = observed_pid
        info.pbi_start_tvsec, info.pbi_start_tvusec = divmod(started, 1_000_000)
        return size

    def process_start(observed_pid: int) -> str:
        if observed_pid != pid:
            raise AssertionError(f"unexpected process: {observed_pid}")
        return NATIVE_PROCESS_START

    def run(argv: list[str], timeout: float = pane_reader.PROGRAM_TIMEOUT_SECONDS, *,
            environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        if argv[1:] == ["-o", "lstart=,tty=", "-p", str(pid)]:
            return subprocess.CompletedProcess(argv, 0, NATIVE_PROCESS_START + " ??\n", "")
        if argv[1:] == ["-a", "-p", str(pid), "-Fn"]:
            return subprocess.CompletedProcess(argv, 1, "", "")
        return program(argv, timeout, environment=environment)

    with (patch.object(pane_reader, "run_program", side_effect=run),
          patch.object(ctypes, "CDLL"),
          patch.object(ctypes, "CFUNCTYPE", return_value=Mock(return_value=generation)),
          patch.object(sessions, "process_start", side_effect=process_start),
          patch.object(session_records, "process_start", side_effect=process_start)):
        yield



def capture_sourced(client: herdr.Herdr) -> list[str]:
    """Record the text of each launch script file the pane shell sources; the launch removes the file."""
    sourced: list[str] = []

    def source(_pane: str, command: list[str], **_options: str) -> None:
        sourced.append(Path(command[1]).read_text(encoding="utf-8"))

    cast(Mock, client.run_in_pane).side_effect = source
    return sourced

class ClaudeForegroundSocket(NamedTuple):
    """A fixture socket response that identifies one foreground Claude process."""

    session: str
    pane: str
    pid: int
    cwd: str | None = None

    @contextmanager
    def installed(self, root: Path) -> Generator[None]:
        """Install the socket and its Linux process files."""
        arguments = {"pane_id": self.pane}
        reply = self.request(self.session, "pane.process_info", **arguments)
        with (foreground_test_support.process_table(root, reply),
              patch.object(pane_reader, "session_socket_request", side_effect=self.request)):
            yield

    def request(self, session: str, method: str, *, pane_id: str) -> dict[str, object]:
        if (session, method, pane_id) != (self.session, "pane.process_info", self.pane):
            raise AssertionError(f"unexpected session socket request: {(session, method, pane_id)}")
        process: dict[str, object] = {"pid": self.pid, "argv": ["claude"]}
        if self.cwd is not None:
            process["cwd"] = self.cwd
        return {"process_info": {"foreground_processes": [process]}}


class CodexForegroundCase(NamedTuple):
    name: str
    info: dict[str, object]
    owner_proved: bool


@contextmanager
def codex_foreground_cases(
    folder: Path, *, proc: Path | None = None,
) -> Generator[tuple[CodexForegroundCase, ...]]:
    """Supply foreground observations and private parent reads."""
    codex = {"pid": 456, "name": "codex", "argv": ["codex"], "cwd": str(folder)}
    claude = {"pid": 457, "name": "claude", "argv": ["claude"], "cwd": str(folder)}
    cases = tuple(CodexForegroundCase(name, {"shell_pid": 455, "foreground_process_group_id": 456,
                                            "foreground_processes": processes}, proved)
                  for name, processes, proved in (
        ("Codex first", [codex, claude], True),
        ("Claude first", [claude, codex], True),
        ("Linux Codex argv is absent", [claude, {"pid": 459, "name": "codex", "argv": ["codex"]}], False),
        ("unrelated foreground process", [codex, claude, {"pid": 458, "name": "editor", "argv": ["editor"]}], False),
        ("two Codex processes", [codex, claude, {**codex, "pid": 460}], False),
    ))
    read_stat = pane_reader.linux_process_stat

    def process_stat(pid: int) -> list[str]:
        if pid in (457, 458):
            return ["S", "456" if pid == 457 else "1"]
        return read_stat(pid)

    with tempfile.TemporaryDirectory() as directory:
        proc = proc if proc is not None else Path(directory)
        for pid, argv in ((456, ["codex"]), (457, ["claude"]), (458, ["editor"])):
            foreground_test_support.write_argv(proc, pid, argv, only_missing=True)
        # This case uses two distinct Codex processes.
        foreground_test_support.write_argv(proc, 460, ["codex"])
        with (patch.dict(os.environ, {"HERDR_PLATFORM": "linux", "HERDR_PROC": str(proc)}),
              patch.object(pane_reader, "linux_process_stat", side_effect=process_stat)):
            yield cases


@contextmanager
def codex_launch_evidence(root: Path, argv: list[str], *, pane_id: str = "w1:p1") -> Generator[dict[str, object]]:
    """Supply one Codex process and keep its launch in a private store."""
    pid = 998070
    identity = fixture_runtime_id("herdr-codex-launch")
    proc = root / "codex-launch-proc"
    (proc / str(pid) / "fd").mkdir(parents=True, exist_ok=True)
    _ = (proc / str(pid) / "cmdline").write_bytes("\0".join(argv).encode())
    _ = (proc / str(pid) / "stat").write_text(f"{pid} (codex) S 1 0 0 " + "0 " * 15 + "1\n")
    reported = argv[argv.index("resume") + 1] if "resume" in argv else identity
    pane: pane_reader.PaneIdentity = {"pane_id": pane_id, "session_id": reported, "workspace_id": "w1"}
    info: dict[str, object] = {"process_info": {"foreground_processes": [
        {"pid": pid, "argv": argv, "cwd": str(root)}]}, "pane": pane}

    def environment(observed_pid: int) -> dict[str, str]:
        if observed_pid != pid:
            raise AssertionError(f"unexpected process: {observed_pid}")
        return {"CODEX_THREAD_ID": identity}

    with (patch.dict(os.environ, {"HERDR_PROC": str(proc),
                                      "HERDR_PANE_RECORD_DIR": str(root / "codex-launch-records")}),
          isolated_staff_file(root / "codex-staff.json", {}),
          native_process_commands(pid),
          patch.object(pane_reader, "herdr_place_of", return_value=herdr.HerdrPlace("agents", pane_id)),
          patch.object(pane_reader.HerdrReader, "panes", return_value=[pane]),
          patch.object(pane_reader.HerdrReader, "result", return_value=info),
          patch.object(pane_reader, "process_environment", side_effect=environment)):
        yield info


# herdr 0.9.0, Mac, 2026-10-16 19:47 EDT: verbatim startup-shell list entries.
STARTUP_PANE_JSON = '{"agent_status":"unknown","cwd":"/Users/natemccoy","focused":false,"foreground_cwd":"/Users/natemccoy","pane_id":"wG:p1","revision":0,"scroll":{"max_offset_from_bottom":0,"offset_from_bottom":0,"viewport_rows":61},"tab_id":"wG:t1","terminal_id":"term_65dfdc73afbe63","workspace_id":"wG"}'
STARTUP_WORKSPACE_JSON = '{"active_tab_id":"wG:t1","agent_status":"unknown","focused":false,"label":"~","number":1,"pane_count":1,"tab_count":1,"workspace_id":"wG"}'


def startup_shell(workspace_id: str) -> tuple[dict[str, object], dict[str, object]]:
    """Adapt the captured shell's identity and home directory for this fixture."""
    workspace = pane_reader.decode_object(STARTUP_WORKSPACE_JSON, "captured startup workspace")
    pane = pane_reader.decode_object(STARTUP_PANE_JSON, "captured startup pane")
    workspace.update(workspace_id=workspace_id, active_tab_id=workspace_id + ":t1")
    pane.update(workspace_id=workspace_id, pane_id=workspace_id + ":p1", tab_id=workspace_id + ":t1",
                cwd=str(Path.home()), foreground_cwd=str(Path.home()))
    return workspace, pane


class NativePaneSessionTests(StaffTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HERDR_BIN": str(Path(herdr.__file__).with_name("fake_herdr.py")),
            "HERDR_PROC": str(self.root / "proc"),
        })))

    def test_message_recipient_lookup_skips_a_candidate_with_an_unreadable_environment(self) -> None:
        denied_pid, recipient_pid = 998070, 998071
        identity = fixture_runtime_id("readable-recipient")
        place = herdr.HerdrPlace("agents", "w1:p1")
        proc = self.root / "proc"
        denied_path = proc / str(denied_pid) / "environ"
        readable_path = proc / str(recipient_pid) / "environ"
        readable_path.parent.mkdir(parents=True)
        readable_path.touch()
        foreground = [{"pid": pid, "argv": ["claude"]} for pid in (denied_pid, recipient_pid)]
        info: dict[str, object] = {"foreground_processes": foreground}
        foreground_test_support.write_reply_argv(proc, info)
        read_bytes = Path.read_bytes
        denied_environments = {denied_path}

        def read_process_file(path: Path) -> bytes:
            if path in denied_environments:
                raise PermissionError(13, "Permission denied", str(path))
            return read_bytes(path)

        with (patch.dict(os.environ, {"HERDR_PROC": str(proc)}),
              patch.object(pane_reader, "_PLATFORM", "linux"),
              patch.object(sessions, "process_start", return_value="fixture-start"),
              patch.object(staff, "runtime_id", return_value=identity) as runtime_id,
              patch.object(Path, "read_bytes", read_process_file)):
            proof = message_proof.ProvedMessageOwner(conversation=identity, pid=recipient_pid, start="fixture-start")
            with message_proof.message_lookup(proof), herdr.process_action():
                with message_proof.message_lookup(message_proof.StrictOwnerProof.REQUIRED):
                    self.assertIsInstance(pane_reader.pane_foreground(place, info), pane_reader.UnknownPaneOwner)
                owner = pane_reader.pane_foreground(place, info)
                self.assertIsInstance(owner, pane_reader.ProvedClaudeForeground)
                assert isinstance(owner, pane_reader.ProvedClaudeForeground)
                self.assertEqual(owner.pid, recipient_pid)
                self.assertEqual(pane_reader.read_foreground_pane_owner(owner, {}).current_identity, identity)
                runtime_id.assert_called_once_with(recipient_pid)
                denied_environments.add(readable_path)
                unknown = pane_reader.pane_foreground(place, info)
                self.assertIsInstance(unknown, pane_reader.UnknownPaneOwner)
                assert isinstance(unknown, pane_reader.UnknownPaneOwner)
                self.assertIn("Permission denied", unknown.reason)
                self.assertIn(str(readable_path), unknown.reason)

            denied_environments.remove(readable_path)
            for other in (replace(proof, conversation=fixture_runtime_id("other-recipient")),
                          replace(proof, pid=denied_pid), replace(proof, start="old-start")):
                with self.subTest(message_owner=other), message_proof.message_lookup(other):
                    self.assertIsInstance(pane_reader.pane_foreground(place, info), pane_reader.UnknownPaneOwner)
            self.assertIsInstance(pane_reader.pane_foreground(place, info), pane_reader.UnknownPaneOwner)
            self.assertIsInstance(pane_reader.foreground_pane_owner(info, for_input=True), pane_reader.UnprovedForegroundOwner)

    def test_close_pane_refuses_when_either_claude_environment_is_unreadable(self) -> None:
        first, second = 998070, 998071
        identity = fixture_runtime_id("closure-target")
        client = herdr.Herdr("agents")
        pane = "w1:p1"
        row = {"pane_id": pane, "terminal_id": "terminal-one"}
        info = {"shell_pid": 998069, "foreground_process_group_id": first,
                "foreground_processes": [{"pid": pid, "argv": ["claude"]} for pid in (first, second)]}
        foreground_test_support.write_reply_argv(self.root / "proc", info)
        for denied_pid in (first, second):
            with self.subTest(denied_pid=denied_pid):
                readable_pid = second if denied_pid == first else first
                proof = message_proof.ProvedMessageOwner(conversation=identity, pid=readable_pid, start="fixture-start")

                def read_environment(process: Path) -> dict[str, str]:
                    if process.name == str(denied_pid):
                        raise PermissionError(13, "Permission denied", str(process / "environ"))
                    return {}

                errors = io.StringIO()
                with (patch.dict(os.environ, {"HERDR_PROC": str(self.root / "proc")}),
                      patch.object(pane_reader, "_PLATFORM", "linux"),
                      patch.object(pane_reader, "read_process_environment", side_effect=read_environment),
                      patch.object(sessions, "process_start", return_value="fixture-start"),
                      patch.object(staff, "runtime_id", return_value=identity),
                      patch.object(client, "pane_row", return_value=row),
                      patch.object(client, "result", return_value={"process_info": info}),
                      patch.object(client, "run") as run,
                      message_proof.message_lookup(proof), redirect_stderr(errors)):
                    self.assertFalse(client.close_pane(pane, target=identity))
                self.assertIn("Permission denied", errors.getvalue())
                run.assert_not_called()

    def test_pane_agent_process_reads_only_the_foreground_agent_without_native_identity(self) -> None:
        from scripts.herdr.test_worker_panes import PaneWorld

        world = PaneWorld()
        world.locations["w1:p1"] = {"pane_id": "w1:p1", "terminal_id": "friend-terminal",
                                    "workspace_id": "w1", "tab_id": "w1:t1"}
        world.activate(fixture_runtime_id("friend-process"), "w1:p1", "codex")
        pid = world.foreground["w1:p1"][0]
        process = self.root / "proc" / str(pid)
        process.mkdir(parents=True)
        write_text_atomic(process / "stat", f"{pid} (fixture) S " + "0 " * 18 + "1\n")
        process_info = world.result
        for exited in (False, True):
            with self.subTest(exited=exited):
                world.process_reads.clear()

                def read_process_info(*arguments: str) -> dict[str, object]:
                    reply = process_info(*arguments)
                    if exited and arguments[:2] == ("pane", "process-info"):
                        write_text_atomic(process / "stat", f"{pid} (fixture) Z " + "0 " * 18 + "1\n")
                    return reply

                with (patch.dict(os.environ, {"HERDR_PROC": str(self.root / "proc")}),
                      patch.object(pane_reader, "_PLATFORM", "linux"),
                      patch.object(world, "result", side_effect=read_process_info),
                      patch.object(world, "native_pane_process", side_effect=AssertionError("no native identity"))):
                    if exited:
                        with self.assertRaisesRegex(herdr_types.HerdrFailure, f"w1:p1: process {pid}: exited"):
                            _ = world.pane_agent_process("w1:p1", "friend-terminal")
                    else:
                        self.assertEqual(world.pane_agent_process("w1:p1", "friend-terminal"), herdr.AgentProcessIdentity(pid, 1))
                self.assertEqual(world.process_reads, ["w1:p1"])
        del world.foreground["w1:p1"]
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "expected one foreground agent"):
            _ = world.pane_agent_process("w1:p1", "friend-terminal")

    def test_prompt_terminal_sends_only_to_the_selected_terminal(self) -> None:
        from scripts.herdr.test_worker_panes import PaneWorld

        world = PaneWorld()
        world.locations["w1:p1"] = {"pane_id": "w1:p1", "terminal_id": "friend-terminal",
                                    "workspace_id": "w1", "tab_id": "w1:t1"}
        with patch.object(world, "native_session", side_effect=AssertionError("no native identity")):
            world.prompt_terminal("w1:p1", "friend-terminal", "Explain the result.")
            world.locations["w1:p1"]["terminal_id"] = "replacement-terminal"
            with self.assertRaisesRegex(herdr_types.HerdrFailure, "terminal changed"):
                world.prompt_terminal("w1:p1", "friend-terminal", "Do not deliver this text.")
        self.assertEqual(len(world.commands), 1)
        self.assertEqual(world.commands[0][:3], ("agent", "prompt", "w1:p1"))
        self.assertIn("Explain the result.", world.commands[0][3])

        for allowed in (True, False):
            with self.subTest(target_allowed=allowed):
                events: list[str] = []
                def check(*_arguments: object, **_options: object) -> bool:
                    events.append("check")
                    return allowed
                def send(*_arguments: object, **_options: object) -> str:
                    self.assertEqual(events, ["check", "callback"])
                    events.append("send")
                    return ""
                with (patch.object(herdr, "check_target", side_effect=check),
                      patch.object(world, "run", side_effect=send)):
                    if allowed:
                        world.prompt("w1:p1", "Continue the work.", target="TEST-session",
                                     on_submission=lambda: events.append("callback"))
                    else:
                        with self.assertRaisesRegex(herdr_types.HerdrFailure, "unproved target"):
                            world.prompt("w1:p1", "Continue the work.", target="TEST-session",
                                         on_submission=lambda: events.append("callback"))
                self.assertEqual(events, ["check", "callback", "send"] if allowed else ["check"])

    def test_native_codex_refuses_unproved_placement_in_and_outside_the_snapshot(self) -> None:
        for report in (nullcontext(), herdr.observation_snapshot()):
            with (report, patch.object(pane_reader, "herdr_places", return_value={}),
                  patch.object(pane_reader, "platform", return_value="linux"),
                  patch.object(pane_reader, "process_environment", side_effect=PermissionError("environment denied")),
                  patch.object(pane_reader, "read_process_environment", side_effect=PermissionError("environment denied")),
                  patch.object(pane_reader, "_process_birth", return_value="1") as birth):
                self.assertIsInstance(pane_reader.herdr_place_of(998077), pane_reader.UnprovedHerdrPlacement)
                with self.assertRaisesRegex(ValueError, "cannot read the placement"):
                    _ = pane_reader.native_process(998077, "codex")
                birth.assert_not_called()

    def test_observed_process_candidates_limit_one_scan_and_keep_the_pid_fallback(self) -> None:
        placement = pane_reader.UnprovedHerdrPlacement("pane cannot be proved")
        pids = frozenset({41, 42})
        with (herdr.observation_snapshot(), herdr.observed_process_candidates(pids),
              patch.object(pane_reader, "herdr_places", return_value=pane_reader.HerdrProcessPlacements({41: placement})) as scan,
              patch.object(pane_reader, "herdr_place_of", return_value=placement) as fallback):
            for pid in (41, 42, 42):
                with self.assertRaisesRegex(ValueError, placement.reason):
                    _ = pane_reader.native_process(pid, "codex")
        scan.assert_called_once_with(pids, include_unplaced=True)
        fallback.assert_called_once_with(42)

    def test_candidate_pane_process_read_requests_only_its_pane(self) -> None:
        with (patch.object(pane_reader, "herdr_binary", return_value="herdr"),
              patch.dict(os.environ, {"HERDR_BIN": ""}), herdr.observation_snapshot(),
              herdr.observed_process_candidates(frozenset({41}))):
            client = herdr.Herdr("fixture")
            info = {"shell_pid": 40}
            with (patch.object(client, "socket_request", return_value={"process_info": info}) as request,
                  patch.object(client, "run", side_effect=AssertionError("use the selected pane socket"))):
                for _ in range(2):
                    reply = client.result("pane", "process-info", "--pane", "one")
                    self.assertEqual(reply["process_info"], info)
        request.assert_called_once_with("pane.process_info", pane_id="one")

    @contextmanager
    def daemon_clients(self, clients: dict[int, list[str]], threads: list[str]) -> Generator[Path]:
        proc = self.root / "clients"
        home = self.root / ".codex1"
        for pid, arguments in {**clients, 101: ["app-server"], 102: ["exec"], 103: ["--no-daemon"]}.items():
            fake_herdr.write_argv(proc, pid, ["codex", *arguments])
            process = proc / str(pid)
            pane = "B" if pid == 42 else "A"
            _ = (process / "environ").write_bytes(f"CODEX_HOME={home}\0HERDR_PANE_ID={pane}".encode())
            (process / "cwd").symlink_to(self.root)
        loaded = [codex_daemon.DaemonSession(thread, str(self.root), "idle", user_thread=True) for thread in threads]
        with (patch.dict(os.environ, {"HERDR_PROC": str(proc)}),
              patch.object(pane_reader, "_PLATFORM", "linux"),
              patch.object(sessions, "process_start", return_value="fixture"),
              patch.object(codex_daemon, "loaded_sessions", return_value=loaded)):
            yield home

    def test_first_read_proves_a_hand_session_before_its_first_prompt(self) -> None:
        thread = fixture_runtime_id("before-first-prompt")
        with self.daemon_clients({41: []}, [thread]):
            self.assertEqual(pane_reader.native_process(41, "codex", "").identity, codex_daemon.DaemonThread(thread))

    def test_daemon_claim_is_independent_of_the_wrong_pane_report(self) -> None:
        first, second = fixture_runtime_id("first"), fixture_runtime_id("second")
        with self.daemon_clients({41: ["resume", first], 42: []}, [first, second]):
            self.assertEqual(pane_reader.native_process(42, "codex", "").current_identity, second)
            self.assertEqual(pane_reader.native_process(41, "codex", "").current_identity, first)
            self.assertEqual(pane_reader.native_process(41, "codex", second).current_identity, first)

    def test_daemon_refuses_ambiguous_clients_and_stale_claims(self) -> None:
        first, second, third = (fixture_runtime_id(name) for name in ("first", "second", "third"))
        for claim, threads in (([], [first, second]), (["resume", first], [first, second, third]),
                               (["resume", first], [second])):
            with self.subTest(threads=threads), self.daemon_clients({41: claim, 42: []}, threads) as home:
                for pid in (41, 42):
                    with self.assertRaises(ValueError) as error:
                        _ = pane_reader.native_process(pid, "codex", first)
                    reason = str(error.exception)
                    if len(threads) != 2:
                        self.assertIn("The client and thread counts do not match.", reason)
                        self.assertIn("-c option", reason)
                        self.assertIn("codex resume <thread>", reason)
                    self.assertIn("[41, 42]", reason)
                    self.assertIn(str(sorted(threads)), reason)
                    self.assertIn(f"Close the other Codex session of {home}, or wait until it ends, then run the command again.", reason)
            shutil.rmtree(self.root / "clients")

    def test_daemon_refuses_a_different_folder_or_unreadable_daemon(self) -> None:
        with self.daemon_clients({41: []}, ["one"]):
            for response, reason in (([codex_daemon.DaemonSession("one", "/other", "idle", True)], "folders differ"),
                                     (codex_daemon.DaemonUnreadable("offline"), "offline")):
                with patch.object(codex_daemon, "loaded_sessions", return_value=response), self.assertRaisesRegex(ValueError, reason):
                    _ = pane_reader.native_process(41, "codex", "one")

    def test_restart_confirms_a_daemon_client_without_a_pane_report(self) -> None:
        target = fixture_runtime_id("restarted")
        client = herdr.Herdr("agents")
        clock = StartupClock()
        batch = herdr.RestartStartupBatch(1, lambda _identity, _step, _elapsed: None)
        row = {"pane_id": "B", "terminal_id": "term"}
        poll = herdr.RestartPanePoll(0, 1, {"B": dict(row)}, {})
        info = {"foreground_processes": [{"pid": 41, "argv": ["codex", "resume", target]}],
                "shell_pid": 40, "foreground_process_group_id": 41}
        reply = subprocess.CompletedProcess[str]([], 0, json.dumps({"result": {"process_info": info}}), "")
        with (self.daemon_clients({41: ["resume", target]}, [target]), batch.use(),
              patch.object(batch, "poll", return_value=poll),
              patch.object(time, "monotonic", lambda: clock.elapsed), patch.object(time, "sleep", clock.advance),
              patch.object(pane_reader, "run_program", return_value=reply),
              patch.object(client, "pane_row", return_value=row), patch.object(client, "command_terminal", return_value="term"),
              patch.object(client, "prompt_input_state", return_value=herdr.PromptInputReady(idle=True)),
              patch.object(client, "run")):
            outcome = client.adopt_restart("B", herdr.RetainedAgentStart("starting", terminal="term"), target,
                                           "codex", herdr.NoOpeningPrompt(), datetime.now(timezone.utc), 1, name="fixture")
            self.assertIsInstance(outcome, herdr.PromptSubmissionNotRequired)

    def test_codex_native_process_refuses_an_unheld_thread_from_environment(self) -> None:
        identity = fixture_runtime_id("unheld-thread")
        proc = self.root / "unheld-proc"
        process = proc / "998079"
        (process / "fd").mkdir(parents=True)
        for arguments, refusal, cause in ((["codex"], pane_reader.CodexPaneStarting, "pane is starting"),
                          (["codex", "app-server", "--managed-daemon"], ValueError, "unsupported subcommand"),
                          (["codex", "exec", "resume", identity], ValueError, "unsupported subcommand"),
                          (["codex", "-c", "resume", identity], ValueError, "invalid configuration value")):
            _ = (process / "cmdline").write_bytes("\0".join(arguments).encode())
            with (self.subTest(arguments=arguments),
                  patch.dict(os.environ, {"HERDR_PROC": str(proc)}),
                  patch.object(pane_reader, "_PLATFORM", "linux"),
                  patch.object(sessions, "process_start", return_value="same-process"),
                  patch.object(pane_reader, "process_environment", return_value={"CODEX_THREAD_ID": identity})):
                with self.assertRaisesRegex(refusal, "Codex launch identity is unavailable") as failure:
                    _ = pane_reader.native_process(998079, "codex")
                self.assertIn(cause, str(failure.exception))

    def test_codex_native_process_accepts_only_the_thread_in_its_resume_arguments(self) -> None:
        identity = fixture_runtime_id("argv-thread")
        wrong = fixture_runtime_id("wrong-thread")
        proc = self.root / "resume-proc"
        process = proc / "998079"
        (process / "fd").mkdir(parents=True)
        for arguments in (["codex", "resume", identity],
                          ["node", "/opt/@openai/codex/bin/codex.js", "resume", identity],
                          ["codex", "-m", "model", "resume", identity]):
            _ = (process / "cmdline").write_bytes("\0".join(arguments).encode())
            with (self.subTest(arguments=arguments),
                  patch.dict(os.environ, {"HERDR_PROC": str(proc)}),
                  patch.object(pane_reader, "_PLATFORM", "linux"),
                  patch.object(sessions, "process_start", return_value="same-process"),
                  patch.object(pane_reader, "process_environment", return_value={"CODEX_THREAD_ID": wrong})):
                self.assertEqual(pane_reader.native_process(998079, "codex").identity, pane_reader.LaunchArgument(identity))

    def test_codex_daemon_client_uses_resume_id_without_rollout_or_exported_thread(self) -> None:
        identity = fixture_runtime_id("daemon-client-resume")
        arguments = ["resume", identity]
        with (codex_launch_evidence(self.root, ["codex", *arguments]) as info,
              patch.object(pane_reader, "_PLATFORM", "linux"),
              patch.object(pane_reader, "process_environment", return_value={}),
              patch.object(sessions, "process_start", return_value="same-process") as birth,
              patch.object(pane_reader, "run_program", return_value=subprocess.CompletedProcess[str](
                  [], 0, json.dumps({"result": info}), ""))):
            client = herdr.Herdr("agents")
            entry = client.codex_launch("w1:p1", arguments)
            self.assertEqual(entry["session_id"], identity)
            self.assertEqual(entry.get("proc_start"), "same-process")
            self.assertNotIn("CODEX_THREAD_ID", entry["environment"])
            birth.side_effect = ["same-process", "reused-pid"]
            with self.assertRaisesRegex(ValueError, "native process start changed"):
                _ = client.codex_launch("w1:p1", arguments)

    def test_codex_launch_reuses_the_foreground_proof(self) -> None:
        identity = fixture_runtime_id("launch-single-proof")
        client = herdr.Herdr("agents")

        def read_stat(pid: int) -> list[str]:
            if pid == 998070:
                raise FileNotFoundError(errno.ENOENT, "fixture stat is missing")
            return {998071: ["S", "998070"], 998072: ["S", "1"]}[pid]

        with codex_foreground_cases(self.root) as cases:
            for case in cases:
                with (self.subTest(case=case.name),
                      codex_launch_evidence(self.root, ["codex", "resume", identity]) as evidence,
                      patch.object(pane_reader, "_PLATFORM", "linux"),
                      patch.object(herdr, "Herdr", return_value=client),
                      patch.object(client, "result", return_value=evidence) as result,
                      patch.object(pane_reader, "linux_process_stat", side_effect=read_stat) as stat_read):
                    processes: list[dict[str, object]] = []
                    for value in pane_reader.json_items(case.info["foreground_processes"], "fixture processes"):
                        process = pane_reader.json_object(value, "fixture foreground process")
                        processes.append({**process, "pid": cast(int, process["pid"]) + 997614})
                    evidence["process_info"] = {"foreground_processes": processes}
                    for pid, argv in ((998071, ["claude"]), (998072, ["editor"]), (998074, ["codex"])):
                        foreground_test_support.write_argv(self.root / "codex-launch-proc", pid, argv)
                    if case.owner_proved:
                        entry = client.codex_launch("w1:p1")
                        self.assertEqual((entry["session_id"], entry.get("pid")), (identity, 998070))
                        stat_read.assert_called_once_with(998071)
                    else:
                        with self.assertRaisesRegex(ValueError, "no unique foreground process"):
                            _ = client.codex_launch("w1:p1")
                    result.assert_called_once_with("pane", "process-info", "--pane", "w1:p1")

    def test_failed_linux_state_read_is_shared_until_a_fresh_proof(self) -> None:
        info: dict[str, object] = {"foreground_processes": [
            {"pid": 456, "argv": ["codex"]}, {"pid": 457, "argv": ["sleep"]},
        ]}
        foreground_test_support.write_reply_argv(self.root / "proc", info)
        with (herdr.observation_snapshot(), patch.object(pane_reader, "_PLATFORM", "linux"),
              patch.object(pane_reader, "linux_process_stat", side_effect=PermissionError("state denied")) as read):
            with self.assertRaises(PermissionError):
                _ = pane_reader.linux_process_parent(457)
            self.assertIsInstance(pane_reader.foreground_pane_owner(info), pane_reader.UnprovedForegroundOwner)
            read.assert_called_once_with(457)
            self.assertIsInstance(pane_reader.foreground_pane_owner(info, for_input=True), pane_reader.UnprovedForegroundOwner)
            self.assertEqual(read.call_args_list, [call(457), call(457)])

    def test_codex_launch_scan_skips_an_exited_process(self) -> None:
        proc = self.root / "launch-scan"
        marker = 'profiles.unit_launch_fixture.model="gpt-6-astra"'
        for pid in (456, 457):
            foreground_test_support.write_argv(proc, pid, ["codex", "-c", marker])
        exited = proc / "456" / "cmdline"
        read_bytes = Path.read_bytes

        for failure_read in (1, 2):
            reads = 0

            def read_cmdline(path: Path) -> bytes:
                nonlocal reads
                if path == exited:
                    reads += 1
                    if reads == failure_read:
                        raise ProcessLookupError("fixture process exited")
                return read_bytes(path)

            with (self.subTest(failure_read=failure_read),
                  patch.dict(os.environ, {"HERDR_PLATFORM": "linux", "HERDR_PROC": str(proc)}),
                  patch.object(Path, "read_bytes", autospec=True, side_effect=read_cmdline)):
                self.assertEqual(herdr.codex_processes_for_launch(marker), (herdr.AgentProcessIdentity(457, 1),))
                self.assertEqual(reads, failure_read)

    def test_codex_target_refreshes_once_when_a_foreground_process_exits(self) -> None:
        identity = fixture_runtime_id("codex-child-exits")
        client = herdr.Herdr("agents")
        place = herdr.HerdrPlace(client.session, "w1:p1")
        row: pane_reader.PaneIdentity = {"pane_id": place.pane, "terminal_id": "fixture-terminal",
                                  "workspace_id": "w1", "session_id": identity}
        native = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "fixture-start", {})
        codex = {"pid": 456, "argv": ["codex"]}
        child = {"pid": 457, "argv": ["exe"]}
        for pid, program in ((456, "codex"), (457, "exe"), (458, "editor")):
            foreground_test_support.write_argv(self.root / "proc", pid, [program])
        request = ("pane", "process-info", "--pane", place.pane)
        for refreshed, outcome, reason in (
            ([codex], True, ""),
            ([codex, child], False, "foreground process ancestry is unavailable"),
            ([codex, {"pid": 458, "argv": ["editor"]}], False, "outside the Codex process tree"),
        ):
            with self.subTest(refreshed=refreshed):
                replies = [json.dumps({"result": {"process_info": {"shell_pid": 455,
                    "foreground_process_group_id": 456, "foreground_processes": processes}}})
                    for processes in ([codex, child], refreshed)]
                def state(pid: int) -> list[str]:
                    if pid == 458:
                        return ["S", "1"]
                    raise FileNotFoundError("fixture process exited")

                with (herdr.observation_snapshot(), patch.object(client, "_process_info_batch"),
                      patch.object(client, "run", side_effect=replies) as read,
                      patch.object(pane_reader, "_PLATFORM", "linux"),
                      patch.object(pane_reader, "linux_process_stat", side_effect=state) as stat_read,
                      patch.object(pane_reader, "native_process", return_value=native) as native_read,
                      redirect_stderr(io.StringIO()) as errors):
                    self.assertEqual(herdr.check_target(identity, action="signal", place=place,
                                                        pane_info=row, client=client), outcome)
                self.assertEqual(read.call_args_list, [call(*request), call(*request)])
                if outcome:
                    self.assertEqual(errors.getvalue(), "")
                    stat_read.assert_called_once_with(457)
                    native_read.assert_called_once_with(456, "codex", identity)
                else:
                    self.assertIn(reason, errors.getvalue())
                    self.assertEqual(stat_read.call_args_list, [call(457), call(refreshed[1]["pid"])])
                    native_read.assert_not_called()

    def test_codex_target_refuses_live_unrelated_foreground_without_refresh(self) -> None:
        identity = fixture_runtime_id("codex-unrelated-foreground")
        client = herdr.Herdr("agents")
        place = herdr.HerdrPlace(client.session, "w1:p1")
        row: pane_reader.PaneIdentity = {"pane_id": place.pane, "terminal_id": "fixture-terminal",
                                  "workspace_id": "w1", "session_id": identity}
        reply = json.dumps({"result": {"process_info": {"shell_pid": 455, "foreground_process_group_id": 456,
            "foreground_processes": [{"pid": 456, "argv": ["codex"]}, {"pid": 457, "argv": ["exe"]}]}}})
        foreground_test_support.write_argv(self.root / "proc", 456, ["codex"])
        foreground_test_support.write_argv(self.root / "proc", 457, ["exe"])
        with (patch.object(client, "run", return_value=reply) as read,
              patch.object(pane_reader, "_PLATFORM", "linux"),
              patch.object(pane_reader, "linux_process_stat", return_value=["S", "1"]) as stat_read,
              patch.object(pane_reader, "native_process") as native_read, redirect_stderr(io.StringIO()) as errors):
            self.assertFalse(herdr.check_target(identity, action="signal", place=place, pane_info=row, client=client))
        self.assertIn("outside the Codex process tree", errors.getvalue())
        read.assert_called_once_with("pane", "process-info", "--pane", place.pane)
        stat_read.assert_called_once_with(457)
        native_read.assert_not_called()

    def test_codex_launch_refreshes_process_state_inside_an_observation(self) -> None:
        identity = fixture_runtime_id("launch-fresh-proof")
        client = herdr.Herdr("agents")
        with (codex_launch_evidence(self.root, ["codex", "resume", identity]) as evidence,
              herdr.observation_snapshot(), patch.object(pane_reader, "_PLATFORM", "linux"),
              patch.object(client, "result", return_value=evidence),
              patch.object(pane_reader, "linux_process_stat", side_effect=[["S", "998070"], ["S", "1"]]) as read):
            foreground_test_support.write_argv(self.root / "codex-launch-proc", 998071, ["exe"])
            info = pane_reader.json_object(evidence["process_info"], "fixture process info")
            info["foreground_processes"] = [
                {"pid": 998070, "argv": ["codex", "resume", identity], "cwd": str(self.root)},
                {"pid": 998071, "argv": ["sleep"]},
            ]
            self.assertEqual(pane_reader.linux_process_parent(998071), 998070)
            with self.assertRaisesRegex(ValueError, "outside the Codex process tree"):
                _ = client.codex_launch("w1:p1")
            self.assertEqual(read.call_args_list, [call(998071), call(998071)])

    def test_invalid_codex_arguments_keep_tokens_out_of_the_full_pane_anomaly(self) -> None:
        for arguments, cause in ((["codex", "--model"], "missing or invalid option value"),
                                 (["codex", "exec"], "unsupported subcommand"),
                                 (["codex", "-c", "invalid"], "invalid configuration value")):
            with (self.subTest(arguments=arguments), codex_launch_evidence(self.root, arguments) as evidence):
                pane = pane_reader.json_object(evidence["pane"], "fixture pane")
                pane.update(session_id=None, tab_id="w1:t1")
                info = pane_reader.json_object(evidence["process_info"], "fixture process info")
                info.update(shell_pid=998069, foreground_process_group_id=998070)
                with redirect_stderr(io.StringIO()) as notes:
                    scan = herdr.Herdr("agents").scan_row_panes(staff.initial_snapshot(), [pane])
                reason = f"pid 998070: Codex launch identity is unavailable: {cause}. Foreground programs are codex"
                self.assertEqual(scan.unknown, [herdr.UnknownPane("w1:p1", "w1:t1", reason)])
                self.assertEqual(notes.getvalue(),
                    f"herdr agents:w1:p1 tab w1:t1: pane evidence is unknown: {reason}; row placement retained\n")

    def test_bare_codex_launch_uses_its_process_instead_of_the_tabs_old_thread(self) -> None:
        _ = self.enterContext(patch.object(pane_reader, "_PLATFORM", "linux"))
        owner = staff.StaffRow(staff.native_id(fixture_runtime_id("bare-client-owner")), "producer", "bare-client",
                              staff.StaffRoot(), current_session=staff.native_id(fixture_runtime_id("bare-client-thread")))
        client = herdr.Herdr("agents")
        with (codex_launch_evidence(self.root, ["codex"]) as info,
              patch.object(client, "panes", side_effect=lambda: [info["pane"]]),
              patch.object(client, "pane_tab", return_value=("workspace", 1, {"name": owner.id})),
              patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((owner,))),
              patch.object(client, "result", return_value=info)):
            entry = client.codex_launch("w1:p1")
            pane_reader.json_object(info["pane"], "fixture pane")["session_id"] = None
            with self.assertRaisesRegex(pane_reader.CodexPaneStarting, "Codex launch identity is unavailable"):
                _ = client.codex_launch("w1:p1")
        self.assertEqual(entry["session_id"], fixture_runtime_id("herdr-codex-launch"))
        self.assertNotEqual(entry["session_id"], owner.current_session)
        self.assertEqual(entry["cwd"], str(self.root))
        self.assertEqual(entry.get("pid"), 998070)

        start = herdr._ForegroundStart(1, 0)  # pyright: ignore[reportPrivateUsage]
        for source, report, failure in (("fresh", True, ""), ("fresh", False, ""),
                                        ("fresh-worker", False, ""),
                                        ("wrapper", False, "no unique foreground process"),
                                        ("two-fresh", False, "Codex launch has no unique foreground process"),
                                        ("invalid-resume", False, "Codex launch identity is unavailable"),
                                        ("herdr-failure", True, "Codex launch process info"),
                                        ("write-failure", True, "Is a directory")):
            with self.subTest(source=source, report=report), tempfile.TemporaryDirectory(dir=self.root) as folder:
                arguments = ["resume", "invalid"] if source == "invalid-resume" else []
                if source == "fresh-worker":
                    arguments = ["--no-daemon", "--model", "gpt-6.1-sol", "--sandbox", "danger-full-access",
                                 "--ask-for-approval", "never", "-c", 'model_reasoning_effort="high"',
                                 "-c", "notice.hide_rate_limit_model_nudge=true"]
                with (codex_launch_evidence(Path(folder), ["codex", *arguments]) as process_info,
                      patch.object(client, "start_command", return_value=subprocess.CompletedProcess[str]([], 0, "", "")),
                      patch.object(herdr, "_foreground_start", return_value=start),
                      redirect_stderr(io.StringIO()) as errors):
                    if not report:
                        pane_reader.json_object(process_info["pane"], "fixture pane")["session_id"] = ""
                    if source in {"fresh", "fresh-worker"}:
                        processes = pane_reader.json_object(process_info["process_info"], "fixture process info")
                        processes.update(shell_pid=998069, foreground_process_group_id=998070)
                    if source == "wrapper":
                        write_text_atomic(Path(folder) / "codex-launch-proc" / "998070" / "cmdline",
                                          "/bin/sh\0fixture-wrapper\0")
                    if source == "two-fresh":
                        processes = pane_reader.json_object(process_info["process_info"], "fixture process info")
                        foreground = pane_reader.json_items(processes["foreground_processes"], "fixture foreground processes")
                        processes["foreground_processes"] = [*foreground,
                            {"pid": 998071, "argv": ["codex"], "cwd": folder}]
                        foreground_test_support.write_argv(Path(folder) / "codex-launch-proc", 998071, ["codex"])
                    if source == "herdr-failure":
                        process_info["process_info"] = "unreadable"
                    if source == "write-failure":
                        (pane_launch.record_directory() / f"{client.session}.json").mkdir(parents=True)
                    outcome = client.start_agent("codex-worker", "w1:p1", "codex", arguments,
                                                 herdr.NoOpeningPrompt(), 1_000)
                self.assertIsInstance(outcome, herdr.PromptSubmissionNotRequired)
                if failure:
                    self.assertEqual(len(errors.getvalue().splitlines()), 1)
                    self.assertIn("legacy launch publication is unavailable:", errors.getvalue())
                    self.assertIn(failure, errors.getvalue())
                    self.assertIn("; launch continues\n", errors.getvalue())
                else:
                    self.assertEqual(errors.getvalue(), "")

    def test_pending_session_exception_refuses_the_opening_prompt(self) -> None:
        client = herdr.Herdr("agents")
        starting = pane_reader.CodexPaneStarting(pane_reader.StartingCodexPane(998070))
        for pending, within_limit, warning in (
            (pane_reader.CodexSessionPending("session is pending"), False,
             "herdr worker:w1:p1: pane is starting; pane retained\n"),
            (starting, True, ""),
            (starting, False, f"herdr worker:w1:p1: {starting.reason}; pane retained\n"),
        ):
            with (self.subTest(pending=type(pending), within_limit=within_limit),
                  patch.object(client, "start_command", return_value=subprocess.CompletedProcess[str]([], 0, "", "")),
                  patch.object(client, "codex_launch", side_effect=pending),
                  patch.object(client, "codex_pane_starting", return_value=within_limit),
                  patch.object(client, "submit_opening_prompt") as submit,
                  patch.object(pane_launch, "write") as publish,
                  redirect_stderr(io.StringIO()) as notes):
                outcome = client.start_agent("worker", "w1:p1", "codex", [], herdr.OpeningPrompt("continue"), 1_000)
                self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
                self.assertEqual(cast(herdr.PromptNotSubmitted, outcome).state, "not_sent")
                self.assertEqual(notes.getvalue(), warning)
                submit.assert_not_called()
                publish.assert_not_called()

    def test_codex_start_limit_read_error_keeps_the_prompt_without_a_warning(self) -> None:
        client = herdr.Herdr("agents")
        starting = pane_reader.CodexPaneStarting(pane_reader.StartingCodexPane(998070))
        unreadable = herdr._ForegroundStartUnavailable.CURRENT  # pyright: ignore[reportPrivateUsage]
        pane = {"pane_id": "w1:p1"}
        info = {"process_info": {"shell_pid": 998069, "foreground_process_group_id": 998070,
                                "foreground_processes": [{"pid": 998070}]}}
        for error in ("pane", "start"):
            with (self.subTest(error=error),
                  patch.object(client, "start_command", return_value=subprocess.CompletedProcess[str]([], 0, "", "")),
                  patch.object(client, "codex_launch", side_effect=starting),
                  patch.object(client, "pane_row", return_value=pane,
                               side_effect=OSError("pane read failed") if error == "pane" else None),
                  patch.object(client, "result", return_value=info),
                  patch.object(herdr, "_foreground_start", return_value=unreadable),
                  patch.object(client, "submit_opening_prompt") as submit,
                  redirect_stderr(io.StringIO()) as notes):
                outcome = client.start_agent("worker", "w1:p1", "codex", [], herdr.OpeningPrompt("continue"), 1_000)
                self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
                self.assertEqual(notes.getvalue(), "")
                submit.assert_not_called()

    def test_codex_launch_removes_retired_identity_before_retaining_the_launch(self) -> None:
        identity = fixture_runtime_id("clean-codex-launch")
        observation = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "same-start", {"SHOWRUNNER_UNIT": "old"})
        with (codex_launch_evidence(self.root, ["codex", "resume", identity]) as info,
              patch.object(pane_reader, "native_process", return_value=observation),
              patch.object(pane_reader, "run_program", return_value=subprocess.CompletedProcess[str](
                  [], 0, json.dumps({"result": info}), ""))):
            entry = herdr.Herdr("agents").codex_launch("w1:p1", ["resume", identity])
        self.assertEqual(entry["environment"], {})

    def test_empty_pane_requires_a_foreground_shell(self) -> None:
        place = herdr.HerdrPlace("agents", "w1:p1")
        shell = 998070
        info = {"shell_pid": shell, "foreground_process_group_id": shell}
        process = {"pid": shell, "argv": ["zsh"]}
        named_shell: dict[str, object] = {**info, "foreground_processes": [{**process, "name": "zsh"}]}
        proc = self.root / "proc"
        with patch.dict(os.environ, {"HERDR_PLATFORM": "linux"}):
            foreground_test_support.write_argv(proc, shell, ["zsh"])
            self.assertEqual(pane_reader.pane_foreground(place, {**info, "foreground_processes": [process]}),
                             pane_reader.ObservedEmpty(place, shell))
            foreground_test_support.write_argv(proc, shell, ["vim"])
            for processes in ([], [process], [{**process, "pid": shell + 1}]):
                evidence = pane_reader.pane_foreground(place, {**info, "foreground_processes": processes})
                self.assertIsInstance(evidence, pane_reader.UnknownPaneOwner)
            self.assertEqual(pane_reader.pane_foreground(place, named_shell), pane_reader.ObservedEmpty(place, shell))
            foreground_test_support.write_argv(proc, shell, [
                "bash", "-p", "/fixture/relaunch_wait.sh", "python3", "/fixture/relaunch.py", "run", "--", "claude"])
            waiting = pane_reader.pane_foreground(place, {**info, "foreground_processes": [{**process, "name": "bash"}]})
            self.assertIsInstance(waiting, pane_reader.PaneWithNonAgentForeground, "A waiting relaunch holds its pane.")
            (proc / str(shell) / "cmdline").unlink()
            self.assertEqual(pane_reader.pane_foreground(place, named_shell), pane_reader.ObservedEmpty(place, shell))

    def test_foreground_process_without_argv_does_not_hide_the_agent(self) -> None:
        identity = fixture_runtime_id("foreground-agent")
        observation = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "same-start", {"CODEX_HOME": str(self.root / ".codex2")})
        info: dict[str, object] = {"shell_pid": 998070, "foreground_process_group_id": 998075,
                "foreground_processes": [{"pid": 998074},
                    {"pid": 998075, "name": "codex", "argv": ["codex"], "cwd": str(self.root)}]}
        foreground_test_support.write_reply_argv(self.root / "proc", info)
        completed = subprocess.CompletedProcess[str]([], 0, json.dumps({"result": {"process_info": info}}), "")
        client = herdr.Herdr("agents")
        with (patch.object(pane_reader, "run_program", return_value=completed),
              patch.object(pane_reader, "linux_process_stat", return_value=["S", "998075"]),
              patch.object(pane_reader, "_PLATFORM", "linux"),
              patch.object(pane_reader, "native_process", return_value=observation) as native,
              native_process_commands(998075),
              patch.object(client, "panes", return_value=[
                  {"pane_id": "w1:p1", "session_id": identity, "workspace_id": "w1"}]),
              patch.object(client, "result", return_value={"process_info": info})):
            self.assertEqual(client.native_pane_process("w1:p1", "codex", 1), observation)
            startup = client.startup_processes("w1:p1", "codex", 1)
            self.assertIsInstance(startup.activity, herdr.AgentProcessPresent)
            launch = client.codex_launch("w1:p1")
            self.assertEqual(launch["session_id"], identity)
        self.assertEqual(native.call_args_list, [call(998075, "codex", identity)] * 2)

    def test_linux_foreground_reads_current_proc_arguments_even_with_a_herdr_answer(self) -> None:
        pid = 998075
        proc = {"HERDR_PROC": str(self.root / "proc"), "HERDR_PLATFORM": "linux"}
        foreground = {"pid": pid, "name": "claude", "cwd": str(self.root), "argv": ["zsh"]}
        info: dict[str, object] = {
            "shell_pid": pid - 1, "foreground_process_group_id": pid, "foreground_processes": [foreground]}
        completed = subprocess.CompletedProcess[str]([], 0, json.dumps({"result": {"process_info": info}}), "")
        arguments = ["claude", "--resume", fixture_runtime_id("proc-foreground"), "", "two words"]
        fake_unit_host.process(proc, pid, pid - 1, arguments, {})
        with (patch.dict(os.environ, proc), patch.object(pane_reader, "run_program", return_value=completed),
              herdr.observation_snapshot()):
            owner = pane_reader.foreground_pane_owner(info)
            self.assertEqual(owner, pane_reader.ProvedClaudeForeground(pid, arguments, str(self.root)))
            startup = herdr.Herdr("agents").startup_processes("w1:p1", "claude", 1)
            self.assertIsInstance(startup.activity, herdr.AgentProcessPresent)
            other_arguments = ["claude", "--resume", fixture_runtime_id("proc-exec")]
            _ = (Path(proc["HERDR_PROC"]) / str(pid) / "cmdline").write_bytes(
                b"\0".join(map(os.fsencode, other_arguments)) + b"\0")
            self.assertEqual(pane_reader.foreground_pane_owner(info),
                             pane_reader.ProvedClaudeForeground(pid, other_arguments, str(self.root)))

    def test_mac_foreground_uses_herdr_arguments(self) -> None:
        pid = 998075
        arguments = ["claude", "--resume", fixture_runtime_id("mac-foreground")]
        info: dict[str, object] = {"foreground_processes": [{"pid": pid, "argv": arguments}]}
        with (patch.dict(os.environ, {"HERDR_PLATFORM": "darwin"}),
              patch.object(pane_reader, "proc_root", side_effect=AssertionError("unexpected /proc read"))):
            self.assertEqual(pane_reader.foreground_pane_owner(info), pane_reader.ProvedClaudeForeground(pid, arguments, None))

    def test_linux_foreground_rejects_arguments_when_the_process_start_changes(self) -> None:
        pid = 998075
        root = self.root / "proc"
        proc = {"HERDR_PROC": str(root), "HERDR_PLATFORM": "linux"}
        info: dict[str, object] = {"foreground_processes": [{"pid": pid, "name": "claude", "argv": ["claude"]}]}
        fake_unit_host.process(proc, pid, pid - 1, ["claude"], {}, started="1")
        read_bytes = Path.read_bytes

        def replace_process_after_read(path: Path) -> bytes:
            raw = read_bytes(path)
            self.assertIn(path.name, ("stat", "cmdline"))
            if path.name == "cmdline":
                fake_unit_host.process(proc, pid, pid - 1, ["claude"], {}, started="2")
            return raw

        with (patch.dict(os.environ, proc), patch.object(Path, "read_bytes", new=replace_process_after_read)):
            owner = pane_reader.foreground_pane_owner(info)
        self.assertEqual(owner, pane_reader.ClaudeForegroundWithoutArgv(
            "claude", "agent argv is unavailable: /proc start time changed", pid))

    def test_linux_foreground_reports_the_errno_when_proc_arguments_are_unreadable(self) -> None:
        pid = 998075
        proc = {"HERDR_PROC": str(self.root / "proc"), "HERDR_PLATFORM": "linux"}
        info: dict[str, object] = {"foreground_processes": [{"pid": pid, "name": "codex", "argv": ["codex"]}]}
        fake_unit_host.process(proc, pid, pid - 1, ["codex"], {})
        read_bytes = Path.read_bytes

        def deny_cmdline(path: Path) -> bytes:
            if path.name == "cmdline":
                raise PermissionError(errno.EACCES, "fixture private detail")
            return read_bytes(path)

        with (patch.dict(os.environ, proc),
              patch.object(Path, "read_bytes", new=deny_cmdline)):
            owner = pane_reader.foreground_pane_owner(info)
        self.assertEqual(owner, pane_reader.ForegroundWithoutArgv("codex",
            "agent argv is unavailable: /proc read EACCES. Foreground programs are codex",
            pid, agent_named=True))

    def test_codex_report_accepts_its_hook_in_the_foreground_group(self) -> None:
        identity = fixture_runtime_id("codex-with-hook")
        row = {"pane_id": "w1:p1", "session_id": identity}
        info: dict[str, object] = {"foreground_processes": [
            {"pid": 998076, "argv": ["python3", str(Path(herdr.__file__).with_name("turn_end.py"))]},
            {"pid": 998075, "argv": ["codex"]}]}
        foreground_test_support.write_reply_argv(self.root / "proc", info)
        observation = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "same-start", {})
        result = subprocess.CompletedProcess[str]([], 0, json.dumps({"result": {"process_info": info}}), "")
        client = herdr.Herdr("agents")
        with patch.object(pane_reader, "run_program", return_value=result), \
                patch.object(pane_reader, "linux_process_stat", return_value=["S", "998075"]), \
                patch.object(pane_reader, "_PLATFORM", "linux"), \
                patch.object(pane_reader, "native_process", return_value=observation) as native, \
                patch.object(client, "result", return_value={"process_info": info}), \
                patch.object(client, "pane_row", return_value=row), \
                patch.object(pane_reader, "HerdrReader", return_value=client):
            self.assertEqual(client.native_pane_process("w1:p1", "codex", 1, pane_row=row), observation)
            self.assertEqual(client.pane_codex_pid("w1:p1"), 998075)
            self.assertEqual(pane_reader.codex_pane_process(998075, herdr.HerdrPlace("agents", "w1:p1")), observation)
        self.assertEqual(native.call_args_list, [call(998075, "codex", identity)] * 2)
        self.assertFalse(herdr.codex_without_session({"foreground_processes": [
            {"pid": 998075, "argv": ["codex"]}, {"pid": 998077, "argv": ["codex"]}]}))

    def test_unknown_codex_option_does_not_appear_in_the_pane_anomaly(self) -> None:
        arguments = ["codex", "--fixture-private-option=private-value"]
        with codex_launch_evidence(self.root, arguments) as evidence:
            pane = pane_reader.json_object(evidence["pane"], "fixture pane")
            pane.update(session_id=None, tab_id="w1:t1")
            info = pane_reader.json_object(evidence["process_info"], "fixture process info")
            info.update(shell_pid=998069, foreground_process_group_id=998070)
            with redirect_stderr(io.StringIO()) as errors:
                scan = herdr.Herdr("agents").scan_row_panes(staff.initial_snapshot(), [pane])
        reason = "pid 998070: Codex launch identity is unavailable: unknown option. Foreground programs are codex"
        self.assertEqual(scan.unknown, [herdr.UnknownPane("w1:p1", "w1:t1", reason)])
        self.assertEqual(errors.getvalue(),
            f"herdr agents:w1:p1 tab w1:t1: pane evidence is unknown: {reason}; row placement retained\n")

    def test_darwin_codex_prompt_uses_the_device_of_stdin(self) -> None:
        identity = fixture_runtime_id("darwin-foreground-child")
        client = herdr.Herdr("agents")
        pane = "w1:p1"
        row = {"pane_id": pane, "terminal_id": "fixture-terminal", "session_id": identity}
        shell, codex, child = 998069, 998070, 998071
        info = {"process_info": {"shell_pid": shell, "foreground_process_group_id": codex,
            "foreground_processes": [{"pid": codex, "argv": ["codex"]},
                                     {"pid": child, "name": "editor", "argv": ["editor", "private-argument"]}]}}
        parent = DARWIN_BSD_INFO()
        parent.pbi_ppid = codex
        terminal = DARWIN_BSD_INFO()
        terminal.e_tdev = 0x1000001
        observed = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "fixture-start", {})
        def bsd_info(pid: int, *, include_zombies: bool = False) -> pane_reader._DarwinProcessBSDInfo:  # pyright: ignore[reportPrivateUsage]
            if pid == child:
                self.assertTrue(include_zombies)
                return parent
            self.assertEqual(pid, shell)
            return terminal

        for fields, error, state in (("r0x1000001\ntCHR\n", "terminal held by editor", 2),
                                     ("tPIPE\n", "", 2), ("tCHR\n", "terminal may be held by editor", 2),
                                     ("", "", 5)):
            parent.pbi_status = state
            with (self.subTest(fields=fields, state=state), patch.dict(os.environ, {"HERDR_PLATFORM": "darwin"}),
                  patch.object(client, "pane_row", return_value=row),
                  patch.object(client, "result", return_value=info),
                  patch.object(client, "composer", return_value=herdr.NoComposer()),
                  patch.object(client, "run") as command,
                  patch.object(pane_reader, "darwin_process_bsd_info", side_effect=bsd_info),
                  patch.object(pane_reader, "native_process", return_value=observed),
                  patch.object(pane_reader, "run_program", return_value=subprocess.CompletedProcess[str](
                      [], 0, f"p{child}\nf0\n{fields}", "")) as lsof):
                if error:
                    with self.assertRaisesRegex(herdr_types.HerdrFailure, f"anomaly: {error}"):
                        client.prompt(pane, "fixture result", target=identity)
                    command.assert_not_called()
                else:
                    client.prompt(pane, "fixture result", target=identity)
                    command.assert_called_once_with("agent", "prompt", pane, script_prompt("fixture result"))
                if state == 5:
                    lsof.assert_not_called()
                else:
                    lsof.assert_called_once_with([os.environ.get("HERDR_LSOF", "lsof"), "-nP", "-a",
                                                  "-p", str(child), "-d", "0", "-Fftr"])

    def test_placement_and_owner_proof_share_process_state_until_input(self) -> None:
        info: dict[str, object] = {"shell_pid": 455, "foreground_process_group_id": 456,
            "foreground_processes": [{"pid": 456, "argv": ["codex"]}, {"pid": 457, "argv": ["hook"]}]}
        foreground_test_support.write_reply_argv(self.root / "proc", info)
        with (patch.object(pane_reader, "_PLATFORM", "linux"),
              patch.object(pane_reader, "linux_process_stat", return_value=["S", "456"]) as read,
              patch.object(pane_reader, "_stdin_device", return_value=pane_reader.NonTerminalStdin.PROVED),
              herdr.observation_snapshot()):
            self.assertEqual(pane_reader.linux_process_parent(457), 456)
            self.assertIsInstance(pane_reader.foreground_pane_owner(info), pane_reader.ProvedCodexForeground)
            read.assert_called_once_with(457)
            self.assertIsInstance(pane_reader.foreground_pane_owner(info, for_input=True), pane_reader.ProvedCodexForeground)
            self.assertEqual(read.call_args_list, [call(457), call(457)])

    def test_foreground_evidence_when_argv_is_unavailable(self) -> None:
        node = {"pid": 457, "name": "node"}
        codex = {"pid": 456, "argv": ["codex"]}
        foreground_test_support.write_argv(self.root / "proc", 456, ["codex"])
        with (patch.object(pane_reader, "_PLATFORM", "linux"),
              patch.object(pane_reader, "linux_process_stat", return_value=["S", "456"])):
            for processes in ([codex, node], [node, codex]):
                with self.subTest(processes=processes):
                    owner = pane_reader.foreground_pane_owner({"foreground_processes": processes})
                    self.assertIsInstance(owner, pane_reader.UnprovedForegroundOwner)

        place = herdr.HerdrPlace("fixture", "w1:p1")
        reason = "agent argv is unavailable"
        claude = {"pid": 458, "name": "claude"}
        shell = {"pid": 459, "name": "sh", "argv": ["sh"]}
        for processes, foreground, pane in (
                ([claude], pane_reader.ClaudeForegroundWithoutArgv("claude", reason, 458),
                 pane_reader.ClaudePaneWithoutArgv(place, reason, 458)),
                ([shell, claude], pane_reader.ClaudeForegroundWithoutArgv("claude", reason, 458),
                 pane_reader.ClaudePaneWithoutArgv(place, reason, 458)),
                ([claude, {"pid": 460, "name": "claude"}], pane_reader.UnprovedForegroundOwner("claude", reason),
                 pane_reader.UnknownPaneOwner(place, reason)),
                ([claude, {**shell, "pid": 458}], pane_reader.UnprovedForegroundOwner("claude", reason),
                 pane_reader.UnknownPaneOwner(place, reason)),
                ([{"pid": True, "name": "claude"}], pane_reader.UnprovedForegroundOwner("claude", reason),
                 pane_reader.UnknownPaneOwner(place, reason))):
            with self.subTest(processes=processes), patch.dict(os.environ, {"HERDR_PLATFORM": "darwin"}):
                info: dict[str, object] = {"foreground_processes": processes}
                self.assertEqual(pane_reader.foreground_pane_owner(info), foreground)
                self.assertEqual(pane_reader.pane_foreground(place, info), pane)

    def test_foreground_input_reads_each_ancestor_and_descendant_once(self) -> None:
        codex, ancestor, child = 456, 457, 458
        processes = [{"pid": ancestor, "argv": ["claude"]}, {"pid": child, "argv": ["hook"]}]
        for pid, program in ((codex, "codex"), (ancestor, "claude"), (child, "hook")):
            foreground_test_support.write_argv(self.root / "proc", pid, [program])
        stats = {ancestor: ["Z", str(codex)], child: ["S", str(ancestor)]}
        for descendants in (processes, processes[::-1]):
            with (self.subTest(descendants=descendants), patch.object(pane_reader, "_PLATFORM", "linux"),
                  patch.object(pane_reader, "linux_process_stat", side_effect=stats.__getitem__) as read,
                  patch.object(pane_reader, "_stdin_device", return_value=pane_reader.NonTerminalStdin.PROVED) as stdin):
                owner = pane_reader.foreground_pane_owner({
                    "shell_pid": 455, "foreground_process_group_id": codex,
                    "foreground_processes": [{"pid": codex, "argv": ["codex"]}, *descendants],
                }, for_input=True)
                self.assertIsInstance(owner, pane_reader.ProvedCodexForeground)
                assert isinstance(owner, pane_reader.ProvedCodexForeground)
                self.assertEqual(owner.terminal_input, pane_reader.CodexTerminalInput.AVAILABLE)
                self.assertCountEqual(read.call_args_list, [call(ancestor), call(child)])
                stdin.assert_called_once_with(child, darwin=False)

    def test_native_pane_process_returns_the_proved_account_and_launch_identity_for_the_exact_codex_pid(self) -> None:
        current = fixture_runtime_id("pane-current-thread")
        launch = fixture_runtime_id("pane-launch-thread")
        observation = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(current), "same-start", {
            "CODEX_THREAD_ID": launch, "CODEX_HOME": str(self.root / ".codex2")})
        payload = {"result": {"process_info": {"foreground_processes": [
            {"pid": 998074, "argv": ["zsh"]}, {"pid": 998075, "argv": ["codex", "resume", launch]}]}}}
        foreground_test_support.write_reply_argv(self.root / "proc", payload["result"])
        completed = subprocess.CompletedProcess[str]([], 0, json.dumps(payload), "")
        with (patch.object(pane_reader, "run_program", return_value=completed),
              patch.object(pane_reader, "linux_process_stat", return_value=["S", "998075"]),
              patch.object(pane_reader, "_PLATFORM", "linux"),
              patch.object(pane_reader, "native_process", return_value=observation) as native):
            observed = herdr.Herdr("agents").native_pane_process("w1:p1", "codex", 1, pane_row={})
        self.assertEqual(observed, observation)
        native.assert_called_once_with(998075, "codex", "")

    def test_held_pane_row_proves_the_native_process_and_session_without_another_pane_read(self) -> None:
        identity = fixture_runtime_id("held-pane-report")
        row = {"pane_id": "w1:p1", "agent_session": {"value": identity}, "agent_type": "codex"}
        observation = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "same-start",
                                               {"UNIT_RUN_DIR": str(self.root)})
        payload = {"result": {"process_info": {"foreground_processes": [
            {"pid": 998075, "argv": ["codex"]}]}}}
        foreground_test_support.write_reply_argv(self.root / "proc", payload["result"])
        result = subprocess.CompletedProcess[str]([], 0, json.dumps(payload), "")
        client = herdr.Herdr("agents")
        with (patch.object(pane_reader, "run_program", return_value=result),
              patch.object(pane_reader, "native_process", return_value=observation) as native,
              patch.object(client, "panes", side_effect=AssertionError("held pane was read again"))):
            process = client.native_pane_process("w1:p1", "codex", 1, pane_row=row)
            self.assertEqual(process.current_identity, identity)
            self.assertEqual(process.environment, observation.environment)
            self.assertEqual(client.native_session("w1:p1", "codex", 1, pane_row=row), identity)
        self.assertEqual(native.call_args_list, [call(998075, "codex", identity)] * 2)

    def test_codex_native_process_uses_its_resume_argument_or_own_pane_report(self) -> None:
        _ = self.enterContext(patch.object(pane_reader, "_PLATFORM", "linux"))
        launch = fixture_runtime_id("native-launch-thread")
        current = fixture_runtime_id("native-replaced-thread")
        environment = {"CODEX_THREAD_ID": launch}
        rows = (
            ("stable", ["codex"], launch, "", pane_reader.PaneSessionReport(current)),
            ("new-foreign-rollout", ["codex"], launch, current, pane_reader.PaneSessionReport(current)),
            ("new-no-rollout", ["codex"], "", current, pane_reader.PaneSessionReport(current)),
            ("resume", ["codex", "resume", launch], "", "", pane_reader.LaunchArgument(launch)),
            ("fork", ["codex", "fork", launch], launch, current, pane_reader.PaneSessionReport(current)),
        )
        for case, arguments, rollout_id, report, expected in rows:
            with self.subTest(case=case):
                proc = self.root / case
                process = proc / "998072"
                descriptors = process / "fd"
                descriptors.mkdir(parents=True)
                foreground_test_support.write_argv(proc, 998072, arguments)
                rollout = proc / "rollout-current.jsonl"
                descriptor = descriptors / "7"
                if rollout_id:
                    write_text_atomic(rollout, json.dumps({"type": "session_meta", "payload": {"id": rollout_id}}) + "\n")
                    descriptor.symlink_to(rollout)

                with (patch.dict(os.environ, {"HERDR_PROC": str(proc)}),
                      patch.object(pane_reader, "_PLATFORM", "linux"),
                      patch.object(sessions, "process_start", return_value="same-process"),
                      patch.object(pane_reader, "process_environment", return_value=environment),
                      patch.object(pane_reader, "herdr_place_of", return_value=herdr.HerdrPlace("fixture", "w1:p1")),
                      patch.object(pane_reader.HerdrReader, "pane_row", return_value={"pane_id": "w1:p1", "session_id": current}),
                      patch.object(pane_reader.HerdrReader, "result", return_value={"process_info": {
                          "foreground_processes": [{"pid": 998072, "argv": arguments}]}})):
                    observed = (pane_reader.native_process(998072, "codex") if case == "stable"
                                else pane_reader.native_process(998072, "codex", report))
                self.assertEqual(observed, pane_reader.NativeAgentProcess(expected, "same-process", environment))
                self.assertEqual(observed.environment["CODEX_THREAD_ID"], launch)

        pending_launches = (
            (["codex"], True, ""),
            (["codex", "--no-daemon", "--model", "gpt-6.1-sol", "--sandbox", "danger-full-access",
              "--ask-for-approval", "never", "-c", 'model_reasoning_effort="high"',
              "-c", "notice.hide_rate_limit_model_nudge=true"], True, ""),
            (["codex", "Explain this repository"], True, ""),
            (["codex", "--", "Explain this repository"], True, ""),
            (["codex", "--model", "test-model", "--no-alt-screen"], True, ""),
            (["codex", "fork", launch], True, ""),
            (["codex", "--config=resume"], False, "invalid configuration value"),
            (["codex", "-cresume"], False, "invalid configuration value"),
            (["codex", '-cmodel="test-model"'], True, ""),
            (["node", "/opt/@openai/codex/bin/codex.js"], True, ""),
            (["codex", "resume", "--last"], False, "bad resume id"),
            (["codex", "exec"], False, "unsupported subcommand"),
            (["codex", "--future-option"], False, "unknown option"),
            (["codex", "--future-option=private-value"], False, "unknown option"),
            (["codex", "--model"], False, "missing or invalid option value"),
            (["codex", "--model", "--no-alt-screen"], False, "missing or invalid option value"),
        )
        for arguments, starting, cause in pending_launches:
            start = herdr._ForegroundStart(1, 0)  # pyright: ignore[reportPrivateUsage]
            with (self.subTest(arguments=arguments), codex_launch_evidence(self.root, arguments) as evidence,
                  patch.object(herdr, "_foreground_start", return_value=start),
                  patch.object(time, "sleep", side_effect=AssertionError("pane readers must not wait"))):
                pane = pane_reader.json_object(evidence["pane"], "fixture pane")
                pane.update(session_id=None, tab_id="w1:t1", terminal_id="starting-terminal")
                info = pane_reader.json_object(evidence["process_info"], "fixture process info")
                info.update(shell_pid=998069, foreground_process_group_id=998070)
                with self.assertRaises(pane_reader.CodexSessionPending if starting else ValueError) as failure:
                    _ = pane_reader.codex_resume_thread(998070)
                identity = pane_reader.codex_launch_identity(998070, "")
                if starting:
                    self.assertIsInstance(identity, pane_reader.StartingCodexPane)
                else:
                    self.assertIsInstance(identity, pane_reader.CodexLaunchIdentityUnknown)
                    assert isinstance(identity, pane_reader.CodexLaunchIdentityUnknown)
                    self.assertEqual(identity.reason, f"pid 998070: Codex launch identity is unavailable: {cause}")
                    self.assertEqual(str(failure.exception), identity.reason)
                client = herdr.Herdr("agents")
                with redirect_stderr(io.StringIO()) as notes:
                    scan = client.scan_row_panes(staff.initial_snapshot(), [pane])
                with redirect_stderr(io.StringIO()):
                    for action in ("keys", "close", "signal"):
                        self.assertFalse(herdr.check_target(
                            current, action=action, place=herdr.HerdrPlace("agents", "w1:p1"),
                            pane_info=client.pane_row("w1:p1"), client=client))
                self.assertEqual(scan.found, {})
                self.assertEqual([(item.pane, item.tab) for item in scan.unknown], [("w1:p1", "w1:t1")])
                if starting:
                    self.assertEqual(notes.getvalue(), "")
                    with (patch.object(codex_daemon, "read_daemons", return_value=[]),
                          patch.object(pane_reader, "herdr_places", return_value={998070: herdr.HerdrPlace("agents", "w1:p1")}),
                          redirect_stderr(io.StringIO()) as conversations_notes):
                        conversations = herdr.codex_conversations()
                    self.assertEqual(conversations.live, {})
                    self.assertEqual(conversations.unknown, ())
                    self.assertEqual(conversations_notes.getvalue(), "")
                else:
                    self.assertIn("unknown", notes.getvalue())
                    self.assertNotIn("starting", notes.getvalue())


    def test_codex_pane_without_identity_stays_quiet_after_the_start_limit(self) -> None:
        _ = self.enterContext(patch.object(pane_reader, "_PLATFORM", "linux"))
        start = herdr._ForegroundStart  # pyright: ignore[reportPrivateUsage]
        with (codex_launch_evidence(self.root, ["codex"]) as evidence,
              patch.object(herdr, "_foreground_start", return_value=start(1, 19)) as birth,
              patch.object(herdr, "_pane_agent_start_limit", return_value=20)):
            pane = pane_reader.json_object(evidence["pane"], "fixture pane")
            pane.update(session_id=None, tab_id="w1:t1", terminal_id="starting-terminal")
            info = pane_reader.json_object(evidence["process_info"], "fixture process info")
            info.update(shell_pid=998069, foreground_process_group_id=998070)
            client = herdr.Herdr("agents")
            record = staff.initial_snapshot()
            with herdr.pane_evidence_run(), redirect_stderr(io.StringIO()) as notes:
                first = client.scan_row_panes(record, [pane])
                self.assertEqual([item.pane for item in first.unknown if item.starting], ["w1:p1"])
                self.assertEqual(notes.getvalue(), "")
                birth.return_value = start(1, 20)
                second = client.scan_row_panes(record, [pane])
                self.assertEqual(second, first)
                self.assertEqual(notes.getvalue(), "")

    def test_codex_pane_without_identity_does_not_block_another_conversation(self) -> None:
        _ = self.enterContext(patch.object(pane_reader, "_PLATFORM", "linux"))
        start = herdr._ForegroundStart(1, 20)  # pyright: ignore[reportPrivateUsage]
        with (codex_launch_evidence(self.root, ["codex"]) as evidence,
              patch.object(herdr, "_foreground_start", return_value=start),
              patch.object(herdr, "_pane_agent_start_limit", return_value=20)):
            pane = pane_reader.json_object(evidence["pane"], "fixture pane")
            pane.update(session_id=None, tab_id="w1:t1", terminal_id="starting-terminal")
            info = pane_reader.json_object(evidence["process_info"], "fixture process info")
            info.update(shell_pid=998069, foreground_process_group_id=998070)
            with (patch.object(herdr, "_process_display_name", return_value="worker"),
                  patch.object(codex_daemon, "read_daemons", return_value=[]),
                  patch.object(pane_reader, "herdr_places", return_value={998070: herdr.HerdrPlace("agents", "w1:p1")})):
                observed = herdr.codex_conversations()
            self.assertEqual(observed.unknown, ())
            self.assertIsInstance(herdr.read_conversation(
                fixture_runtime_id("other-codex-conversation"), "codex", codex=observed), herdr.StoppedConversation)

    def test_worker_start_marker_is_removed_after_the_launcher_dies(self) -> None:
        from scripts.lib import process_start

        record_start = herdr._record_worker_start  # pyright: ignore[reportPrivateUsage]
        active_start = herdr._active_worker_start  # pyright: ignore[reportPrivateUsage]
        records = self.root / "worker-start-records"
        with (patch.dict(os.environ, {"HERDR_PANE_RECORD_DIR": str(records)}),
              patch.object(process_start, "process_start", return_value=process_start.Started("123")) as owner,
              record_start("agents", "terminal", "codex", 60_000)):
            marker, = (records / "starting").iterdir()
            self.assertTrue(active_start("agents", "terminal", "codex"))
            owner.return_value = process_start.Gone()
            self.assertFalse(active_start("agents", "terminal", "codex"))
            self.assertFalse(marker.exists())

    def test_launch_argument_cannot_prove_the_current_pane_session(self) -> None:
        launch = fixture_runtime_id("native-fallback-launch")
        proc = self.root / "fallback-proc"
        (proc / "998076" / "fd").mkdir(parents=True)
        foreground_test_support.write_argv(proc, 998076, ["codex", "resume", launch])
        environment = {"CODEX_THREAD_ID": launch}
        payload = {"result": {"process_info": {"foreground_processes": [
            {"pid": 998076, "argv": ["codex", "resume", launch]}]}}}
        completed = subprocess.CompletedProcess[str]([], 0, json.dumps(payload), "")
        with (patch.dict(os.environ, {"HERDR_PROC": str(proc)}),
              patch.object(pane_reader, "_PLATFORM", "linux"),
              patch.object(sessions, "process_start", return_value="same-process"),
              patch.object(pane_reader, "process_environment", return_value=environment),
              patch.object(pane_reader, "run_program", return_value=completed)):
            observed = pane_reader.native_process(998076, "codex")
            with self.assertRaisesRegex(herdr_types.HerdrFailure, "launch argument does not prove"):
                _ = herdr.Herdr("agents").native_session("w1:p1", "codex", 1)
        self.assertEqual(observed.identity, pane_reader.LaunchArgument(launch))
        self.assertEqual(observed.started, "same-process")
        self.assertEqual(observed.environment, environment)
        with self.assertRaisesRegex(ValueError, "launch argument does not prove"):
            _ = observed.current_identity

    def test_native_pane_identity_uses_its_exact_claude_pid_registry_without_an_exported_id(self) -> None:
        identity = fixture_runtime_id("herdr-native-Claude")
        registry = Path(os.environ["NOTIFIER_SESSIONS_DIR"]) / f"{os.getpid()}.json"
        observation: dict[str, object] = {"pid": os.getpid(), "sessionId": identity,
            "procStart": NATIVE_PROCESS_START, "name": "same-name",
            "messagingSocketPath": str(self.root / "private.sock"), "updatedAt": 1}
        self.write_json(registry, observation)
        payload = {"result": {"process_info": {"foreground_processes": [
            {"pid": os.getpid(), "argv": ["claude", "-n", "same-name"]}]}}}
        foreground_test_support.write_reply_argv(self.root / "proc", payload["result"])
        result = subprocess.CompletedProcess[str]([], 0, json.dumps(payload), "")
        with (patch.object(pane_reader, "run_program", return_value=result),
              native_process_commands(os.getpid()),
              patch.object(pane_reader, "process_environment", return_value={}),
              patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": ""})):
            self.assertEqual(herdr.Herdr("agents").native_session("w1:p1", "claude", 1), identity)
            observation["procStart"] = "reused-process-id"
            self.write_json(registry, observation)
            with self.assertRaisesRegex(herdr_types.HerdrFailure, "native registry identity is unavailable"):
                _ = herdr.Herdr("agents").native_session("w1:p1", "claude", 1)

    def test_codex_native_process_refuses_a_changed_process_after_proving_its_thread(self) -> None:
        launch = fixture_runtime_id("changed-process-launch")
        current = fixture_runtime_id("changed-process-thread")
        with (patch.object(pane_reader, "_PLATFORM", "linux"),
              patch.object(sessions, "process_start", side_effect=["first-process", "reused-pid"]),
              patch.object(pane_reader, "process_environment", return_value={"CODEX_THREAD_ID": launch}),
              patch.object(pane_reader, "herdr_place_of", return_value=pane_reader.NotInHerdr()),
              patch.object(pane_reader, "codex_launch_identity", return_value=pane_reader.PaneSessionReport(current))):
            with self.assertRaisesRegex(ValueError, "native process start changed"):
                _ = pane_reader.native_process(998073, "codex", current)


class CodexAnomalyNameTests(StaffTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(patch.object(codex_daemon, "read_daemons", return_value=[]))

    def test_codex_managed_daemon_distinguishes_thread_holders(self) -> None:
        managed = ["/opt/bin/codex", "app-server", "--listen", "unix://",
                   "--analytics-default-enabled", "--managed-daemon"]
        wrapped = ["node", "/opt/@openai/codex/bin/codex.js", *managed[1:]]
        for arguments, expected in ((managed, True), (wrapped, True),
                (["nodejs", *wrapped[1:]], True), (managed[:-1], False),
                (["codex", "resume", "thread"], False), ([], False),
                (["other", "app-server", "--managed-daemon"], False)):
            with self.subTest(arguments=arguments):
                self.assertEqual(herdr.codex_managed_daemon(arguments), expected)

    def test_unknown_process_must_still_exist_at_the_end_of_the_scan(self) -> None:
        root = self.root / "unknown"
        stat = root / "42/stat"
        stat.parent.mkdir(parents=True)
        scan = pane_reader.CodexProcessScan(root, [], [], [(42, "Codex thread unknown")])
        read = Path.read_text

        def read_then_exit(path: Path) -> str:
            text = read(path)
            if path == stat and stage == "after":
                path.unlink()
            return text

        for stage in ("before", "after", "missing leader"):
            if stage != "before":
                _ = stat.write_text("42 (codex) S 1 42 41 1 42")
            with (self.subTest(stage=stage), patch.object(pane_reader, "_PLATFORM", "linux"),
                  patch.object(pane_reader, "codex_process_scan", return_value=scan),
                  patch.object(Path, "read_text", read_then_exit),
                  patch.object(herdr, "_process_display_name", return_value="worker")):
                result = herdr.read_conversation("thread", "codex")
                if stage == "missing leader":
                    self.assertIsInstance(result, herdr.UnknownConversation)
                else:
                    self.assertIsInstance(result, herdr.StoppedConversation)

        for error in (pane_reader.DarwinProcessGone("exited"), PermissionError()):
            with (self.subTest(error=error), patch.object(pane_reader, "_PLATFORM", "darwin"),
                  patch.object(pane_reader, "codex_process_scan", return_value=scan),
                  patch.object(pane_reader, "run_program", side_effect=OSError()),
                  patch.object(pane_reader, "darwin_process_identity", side_effect=error),
                  patch.object(herdr, "_process_display_name", return_value="worker")):
                expected = herdr.StoppedConversation if isinstance(error, pane_reader.DarwinProcessGone) else herdr.UnknownConversation
                self.assertIsInstance(herdr.read_conversation("thread", "codex"), expected)

    def test_pane_reports_prove_threads_and_quiet_clients_report_unknown(self) -> None:
        proc = self.root / "proc"
        process = proc / "42"
        (process / "fd").mkdir(parents=True)
        _ = (process / "cmdline").write_bytes(b"codex\0app-server\0--managed-daemon\0")
        _ = (process / "environ").write_bytes(b"")
        live = fixture_runtime_id("thread-one")
        reports: dict[str, str] = {}

        def pane_row(pane: str) -> pane_reader.PaneIdentity:
            return {"pane_id": pane, "workspace_id": "w1", "session_id": reports.get("pane", "")}

        for pid, argv in enumerate((["codex"], ["codex", "resume", "thread"],
                ["codex", "-m", "model", "-C", "/tmp", "--profile", "work", "resume", "thread"],
                ["codex", "--model=model", "-C/tmp", "--profile=work", "resume", "thread"],
                ["codex", "-c", "key=value", "app-server", "--listen", "unix://"],
                ["codex", "app-server", "daemon", "pid-update-loop"]), 43):
            (proc / str(pid) / "fd").mkdir(parents=True)
            _ = (proc / str(pid) / "cmdline").write_bytes("\0".join(argv).encode())
            _ = (proc / str(pid) / "environ").write_bytes(b"")
            _ = (proc / str(pid) / "stat").write_text("unreadable")
        with (patch.dict(os.environ, {"HERDR_PROC": str(proc)}),
              patch.object(pane_reader, "_PLATFORM", "linux"),
              patch.object(sessions, "process_start", return_value="fixture-start"),
              patch.object(pane_reader, "herdr_places", side_effect=lambda: {
                  43: herdr.HerdrPlace("fixture", "pane")} if reports else {}),
              patch.object(pane_reader.HerdrReader, "pane_row", side_effect=pane_row),
              patch.object(pane_reader.HerdrReader, "result", return_value={"process_info": {
                  "foreground_processes": [{"pid": 43, "argv": ["codex"]}]}}),
              redirect_stderr(io.StringIO()) as output):
            self.assertEqual(herdr.running_codex_threads(thread_host=lambda _arguments: False), set())
            self.assertEqual(len(output.getvalue().splitlines()), 5)
            self.assertTrue(all("Codex thread unknown" in line for line in output.getvalue().splitlines()))
            reports["pane"] = live
            (proc / "43/stat").unlink()
            foreground_test_support.write_argv(proc, 43, ["codex"])
            self.assertEqual(herdr.running_codex_threads(thread_host=herdr.codex_managed_daemon), {live})
            reports.clear()
            _ = (proc / "43/stat").write_text("unreadable")
            self.assertEqual(herdr.running_codex_threads(thread_host=herdr.codex_managed_daemon), set())
            self.assertEqual(len(output.getvalue().splitlines()), 14)
            self.assertTrue(all("Codex thread unknown" in line for line in output.getvalue().splitlines()))

    def assert_unknown_codex_note(self, source: Literal["tab", "registry", "pid"]) -> None:
        pid = 998071
        proc = self.root / "unknown-codex-proc"
        process = proc / str(pid)
        (process / "fd").mkdir(parents=True)
        _ = (process / "cmdline").write_bytes(b"codex\0--no-daemon\0")
        _ = (process / "environ").write_bytes(b"")
        _ = (process / "stat").write_text("unreadable")
        records: list[sessions.SessionRecord] = [{
            "pid": pid + 1, "sessionId": fixture_runtime_id("unrelated-registry-process"),
            "name": "unrelated", "messagingSocketPath": "", "updatedAt": 1, "tmux": "", "formerNames": [],
        }, {
            "pid": pid, "sessionId": fixture_runtime_id("named-registry-process"),
            "name": "registry-name", "messagingSocketPath": "", "updatedAt": 1, "tmux": "", "formerNames": [],
        }]
        output = io.StringIO()
        with (patch.dict(os.environ, {"HERDR_PROC": str(proc), "HERDR_BIN": MISSING_HERDR_BIN}),
              patch.object(pane_reader, "_PLATFORM", "linux"),
              patch.object(sessions, "process_start", return_value="fixture-start"),
              patch.object(pane_reader, "herdr_place_of") as placement,
              patch.object(pane_reader, "codex_pane_process", side_effect=ValueError("thread unavailable")),
              patch.object(pane_reader.HerdrReader, "result") as result,
              patch.object(sessions, "running_sessions", return_value=records) as registry,
              redirect_stderr(output)):
            if source == "tab":
                placement.return_value = herdr.HerdrPlace("agents", "w1:p1")
                result.side_effect = [{"panes": [{"pane_id": "w1:p1", "tab_id": "w1:t1", "workspace_id": "w1"}]},
                    {"tabs": [{"tab_id": "w1:t2", "label": "other-tab", "workspace_id": "w1"},
                              {"tab_id": "w1:t1", "label": "morty", "workspace_id": "w1"}]},
                    {"workspaces": [{"workspace_id": "w1", "label": "agents"}]}]
            else:
                placement.return_value = pane_reader.UnprovedHerdrPlacement("placement is unavailable")
            if source == "pid":
                registry.side_effect = OSError("registry is unavailable")
            with self.assertRaisesRegex(pane_reader.CodexPaneStarting, "Codex launch identity is unavailable"):
                _ = pane_reader.native_process(pid, "codex", "")
            self.assertEqual(herdr.running_codex_threads(thread_host=lambda _argv: False), set())
            name = {"tab": "morty", "registry": "registry-name", "pid": f"pid {pid}"}[source]
            self.assertEqual(output.getvalue(), f"anomaly: {name} (Codex thread unknown); not blocking\n")
            placement.assert_called_once_with(pid)
            if source == "tab":
                self.assertNotIn(str(pid), output.getvalue())
                self.assertEqual(result.call_args_list, [call("pane", "list"), call("tab", "list"), call("workspace", "list")])
                registry.assert_not_called()
            else:
                result.assert_not_called()
                registry.assert_called_once_with()

    def test_unknown_codex_note_uses_the_tab_label_before_the_registry_name(self) -> None:
        self.assert_unknown_codex_note("tab")

    def test_unknown_codex_note_uses_the_registry_name_when_placement_is_unavailable(self) -> None:
        self.assert_unknown_codex_note("registry")

    def test_unknown_codex_note_uses_the_pid_when_both_name_readers_fail(self) -> None:
        self.assert_unknown_codex_note("pid")


class StartupClock:
    elapsed: float = 0.0

    def advance(self, seconds: float) -> None:
        self.elapsed += seconds


class ShellKeyboardTests(unittest.TestCase):
    def test_killed_agent_leaves_both_launch_lines_intact(self) -> None:
        kitty, modify_other_keys = b"\x1b[>7u" * 2, b"\x1b[>4;2m"
        for modes in (b"", kitty, modify_other_keys, kitty + modify_other_keys):
            with self.subTest(modes=modes), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                master, slave = os.openpty()
                try:
                    with (patch.dict(os.environ, {"HOME": folder}),
                          fake_current_scope(root, "target.scope") as updates,
                          patch.object(pane_reader, "_PLATFORM", "linux")):
                        self.check_launch(master, slave, modes)
                        expected = ["--user", "set-property", "--runtime", "target.scope",
                                    *agent_memory_properties(runtime=True)]
                        self.assertEqual(updates.read_text().splitlines(), [" ".join(expected)])
                finally:
                    os.close(slave)
                    os.close(master)

    def check_launch(self, master: int, slave: int, modes: bytes) -> None:
        kitty = modify_other_keys = False
        typed = ""
        title = "old title"
        keys: list[bytes] = []
        lines: list[str] = []
        client = herdr.Herdr("agents")

        def render() -> None:
            nonlocal kitty, modify_other_keys, title
            while select.select([master], [], [], 0)[0]:
                data = os.read(master, 4096)
                for part in data.split(b"\x1b")[1:]:
                    if part in (b"[>7u", b"[<99u"):
                        kitty = part == b"[>7u"
                    elif part in (b"[>4;2m", b"[>4;0m"):
                        modify_other_keys = part == b"[>4;2m"
                    else:
                        self.assertTrue(part.startswith(b"]2;") and part.endswith(b"\x07"), part)
                        title = part[3:-1].decode()

        if modes:
            program = "import os, signal, sys; os.write(1, bytes.fromhex(sys.argv[1])); signal.pause()"
            with subprocess.Popen([sys.executable, "-I", "-S", "-c", program, modes.hex()], stdout=slave) as child:
                try:
                    self.assertTrue(select.select([master], [], [], 5)[0])
                finally:
                    child.terminate()
            self.assertEqual(child.returncode, -signal.SIGTERM)
            render()
            self.assertEqual((kitty, modify_other_keys), (b"[>7u" in modes, b"[>4;2m" in modes))

        def run(*args: str, **_options: object) -> str:
            nonlocal typed
            render()
            if args == ("pane", "get", "worker"):
                return json.dumps({"result": {"pane": {"terminal_title": title}}})
            if args == ("pane", "send-keys", "worker", "ctrl+g"):
                if kitty:
                    keys.append(b"\x1b[103;5u")
                    typed += "3;5u"
                elif modify_other_keys:
                    keys.append(b"\x1b[27;5;103~")
                    typed += ";5;103~"
                else:
                    keys.append(b"\x07")
                    typed = ""
            elif args[:2] == ("pane", "read"):
                return "fixture% " + typed
            else:
                self.assertEqual(args[:3], ("pane", "run", "worker"))
                lines.append(typed + args[3])
                typed = ""
            return ""

        with (patch.object(herdr, "check_target", return_value=True),
              patch.object(client, "pane_row", return_value=pane_reader.NoPane("worker")),
              patch.object(client, "run", side_effect=run),
              patch.object(pane_reader, "shell_terminal", return_value=Path(os.ttyname(slave)))):
            client.run_in_pane("worker", herdr.AgentLaunchCommand([".", "/fixture/launch"]))
            self.assertEqual(keys, [b"\x07"])
            self.assertEqual(split_scope_preamble(lines[0])[1], ". /fixture/launch")
            run_scope_preamble(lines[0])
            # A reset is harmless when the mode is already off.
            _ = os.write(slave, b"\x1b[>4;0m")
            client.run_in_pane("worker", ["codex", "resume", "thread"], terminal="one", exit_marker="herdr-exit-123")
        self.assertEqual(keys, [b"\x07", b"\x07"])
        self.assertEqual(title, "old title")
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[1].partition("; (cd / && ")[0],
                         r"if codex resume thread; then :; fi; printf '\n%s%s\n' herdr-exit -123")


    def test_damaged_key_needs_a_new_marker_before_each_retry(self) -> None:
        for damage in ("3;5u", ";5;103~"):
            with self.subTest(damage=damage):
                self.check_reset("retry", damage)

    def test_damaged_key_and_missing_marker_stop_at_the_deadline(self) -> None:
        for failure, damage in (("damaged", "3;5u"), ("damaged", ";5;103~"), ("missing", "3;5u")):
            with self.subTest(failure=failure, damage=damage):
                self.check_reset(failure, damage)

    def check_reset(self, case: str, damage: str) -> None:
        client = herdr.Herdr("agents")
        clock = StartupClock()
        markers: list[str] = []
        keys: list[str] = []
        commands: list[str] = []
        title = "old\x1b\x07title"
        reads = 0

        def write(_fd: int, data: bytes) -> int:
            nonlocal reads, title
            if data.startswith(b"\x1b[<99u"):
                prefix = b"\x1b[<99u\x1b[>4;0m\x1b]2;"
                self.assertTrue(data.startswith(prefix) and data.endswith(b"\x07"))
                marker = data[len(prefix):-1].decode()
                self.assertTrue(marker)
                self.assertNotIn(marker, markers)
                markers.append(marker)
                reads = 0
            else:
                self.assertEqual(data, b"\x1b]2;oldtitle\x07")
                title = "oldtitle"
            return len(data)

        def run(*args: str, **_options: object) -> str:
            nonlocal reads
            if args == ("pane", "get", "worker"):
                current = title
                if len(markers) > len(keys):
                    reads += 1
                    if reads == 1 and len(markers) > 1:
                        current = markers[-2]
                    elif reads > 1 and case != "missing":
                        current = markers[-1]
                return json.dumps({"result": {"pane": {"terminal_title": current}}})
            if args == ("pane", "send-keys", "worker", "ctrl+g"):
                self.assertEqual(reads, 2)
                self.assertEqual(len(markers), len(keys) + 1)
                self.assertEqual(title, "oldtitle")
                keys.append(markers[-1])
            elif args[:2] == ("pane", "read"):
                return f"fixture% {damage} " if case == "damaged" or len(keys) == 1 else "fixture% "
            else:
                self.assertEqual(args[:3], ("pane", "run", "worker"))
                commands.append(args[3])
            return ""

        limit = 4.5 * herdr.PANE_POLL_SECONDS
        with (patch.object(herdr, "check_target", return_value=True),
              patch.object(time, "monotonic", lambda: clock.elapsed),
              patch.object(time, "sleep", side_effect=clock.advance),
              patch.object(pane_reader, "PROGRAM_TIMEOUT_SECONDS", limit),
              patch.object(pane_reader, "shell_terminal", return_value=Path("/fixture/tty")),
              patch.object(os, "open", return_value=99) as opened, patch.object(os, "close"),
              patch.object(os, "write", side_effect=write),
              patch.object(client, "pane_row", return_value=pane_reader.NoPane("worker")),
              patch.object(client, "run", side_effect=run)):
            if case == "retry":
                client.run_in_pane("worker", ["echo", "clean"])
                self.assertEqual(commands, ["echo clean"])
                self.assertEqual(len(keys), 2)
                self.assertAlmostEqual(clock.elapsed, 3 * herdr.PANE_POLL_SECONDS)
            else:
                error = ("Herdr did not confirm the keyboard reset of the pane in time" if case == "missing"
                         else "no clean shell prompt after Ctrl-G")
                with self.assertRaisesRegex(herdr_types.HerdrFailure, error):
                    client.run_in_pane("worker", ["echo", "clean"])
                self.assertEqual(commands, [])
                self.assertEqual(len(keys), 0 if case == "missing" else 2)
                self.assertEqual(clock.elapsed, limit)
            opened.assert_called_with(Path("/fixture/tty"), os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
        self.assertEqual(title, "oldtitle")

    def test_terminal_failure_warns_once_and_preserves_the_launch(self) -> None:
        for failure in ("lookup", "open", "short write"):
            client = herdr.Herdr("agents")
            with (self.subTest(failure=failure), redirect_stderr(io.StringIO()) as errors,
                  patch.object(herdr, "check_target", return_value=True),
                  patch.object(client, "pane_row", return_value=pane_reader.NoPane("worker")),
                  patch.object(client, "result", return_value={"pane": {}}),
                  patch.object(client, "run", side_effect=["", "fixture% ", ""]) as run,
                  patch.object(pane_reader, "shell_terminal", return_value=Path("/fixture/tty")) as lookup,
                  patch.object(os, "open", return_value=99) as opened, patch.object(os, "close"),
                  patch.object(os, "write", return_value=1)):
                if failure == "lookup":
                    lookup.side_effect = herdr_types.HerdrFailure("no terminal")
                if failure == "open":
                    opened.side_effect = PermissionError("cannot open")
                client.run_in_pane("worker", ["echo", "clean"])
                self.assertEqual(len(errors.getvalue().splitlines()), 1)
                self.assertEqual(run.call_args_list[0].args, ("pane", "send-keys", "worker", "ctrl+g"))
                self.assertEqual(run.call_args.args, ("pane", "run", "worker", "echo clean"))


class WaitingAgentCLI:
    """A waiting CLI whose clock also advances the fake pane's processes."""

    def __init__(self, clock: StartupClock, ready_after: float, on_wait: Callable[[], None]) -> None:
        self.clock: StartupClock = clock
        self.ready_after: float = ready_after
        self.on_wait: Callable[[], None] = on_wait
        self.returncode: int | None = None  # Popen's external running-process state.
        self.killed: bool = False

    def __enter__(self) -> WaitingAgentCLI:
        return self

    def __exit__(self, kind: object, value: object, traceback: object) -> None:
        pass

    def poll(self) -> int | None:
        if self.clock.elapsed >= self.ready_after:
            self.returncode = 0
        return self.returncode

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        if timeout is not None:
            self.clock.elapsed += timeout
            self.on_wait()
        if self.poll() is None:
            if timeout is None:
                raise AssertionError("unbounded collection of a running CLI")
            raise subprocess.TimeoutExpired(["fake agent start"], timeout)
        return "CLI completed", ""

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


# The probe that each transient server start runs before it gives panes their own scopes.
def scope_probe() -> list[str]:
    return ["--user", "--scope", "--quiet", "--collect", "--slice=app-agents.slice",
            *agent_memory_properties(), "--", "true"]
PROCESS_SESSIONS = pane_reader.process_sessions
STARTUP_PROCESSES = herdr._startup_processes  # pyright: ignore[reportPrivateUsage]
STARTUP_PROCESS_READER = herdr._startup_process_reader  # pyright: ignore[reportPrivateUsage]
PROMPT_RECIPIENT_PROCESS = herdr.prompt_recipient_process


@final
class PromptSubmissionTests(unittest.TestCase):
    """Real scratch transcripts, with every pane command and elapsed second faked."""

    root: Path = Path()
    transcript: herdr.SessionTranscript = herdr.SessionTranscript(Path(), "fixture")
    path: Path = Path()
    launched_at: datetime = datetime(2026, 10, 17, tzinfo=timezone.utc)
    elapsed: float = 0
    ready_at: float = 0
    typed: list[tuple[str, str, float]] = []
    enters: list[tuple[str, tuple[str, ...]]] = []
    ready_panes: list[str] = []
    screen: str = ""
    typed_screen: str = ""
    drop_before: float = 0
    drop_all: bool = False
    working_until: float = 0
    turn_delay: float = 0
    events: list[tuple[float, Callable[[], None]]] = []
    submit_on_type: bool = False
    submit_on_enter: int = 0
    client: herdr.Herdr = cast(herdr.Herdr, Mock())
    start: Mock = Mock()
    read: Mock = Mock()
    stop_key_transport: Callable[[], None] = lambda: None

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        proc = self.root / "proc"
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"HOME": str(self.root),
            "HERDR_BIN": MISSING_HERDR_BIN, "HERDR_PROC": str(proc)}, clear=True)))
        foreground_test_support.write_argv(proc, 23456, ["claude"])
        self.transcript = herdr.SessionTranscript(self.root / ".claude3", "moved-session")
        self.path = self.transcript.config_dir / "projects/project/moved-session.jsonl"
        self.path.parent.mkdir(parents=True)
        self.launched_at = datetime.now(timezone.utc)
        self.elapsed = 0.0
        self.ready_at = 0.0
        self.typed = []
        self.enters = []
        self.ready_panes = []
        self.screen = "────────\n❯ \n────────"
        self.typed_screen = ""
        self.drop_before = 0
        self.drop_all = False
        self.working_until = 0
        self.turn_delay = 0
        self.events = []
        self.submit_on_type = False
        self.submit_on_enter = 0
        self.client = herdr.Herdr("agents")
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        _ = self.enterContext(patch.object(herdr, "_tab_staff", return_value=staff.initial_snapshot()))
        _ = self.enterContext(patch.object(herdr, "Herdr", return_value=self.client))
        _ = self.enterContext(patch.object(self.client, "panes", return_value=[
            {"pane_id": "destination:p1", "terminal_id": "destination-terminal", "session_id": self.transcript.session_id}]))
        _ = self.enterContext(patch.object(self.client, "pane_activity", return_value=herdr.PaneRunning(("claude",))))
        _ = self.enterContext(patch.object(self.client, "native_session", return_value=self.transcript.session_id))
        _ = self.enterContext(patch.object(self.client, "result", return_value={"process_info": {
            "shell_pid": 23455, "foreground_process_group_id": 23456,
            "foreground_processes": [{"pid": 23456, "name": "claude", "argv": ["claude"]}]}}))
        _ = self.enterContext(patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(
            pane_reader.PaneSessionReport(self.transcript.session_id), "fixture-prompt-recipient", {})))
        _ = self.enterContext(patch.object(herdr, "prompt_recipient_process",
            return_value=herdr.PromptRecipientProcess(23456, "fixture-prompt-recipient")))
        _ = self.enterContext(patch.object(time, "monotonic", side_effect=lambda: self.elapsed))
        _ = self.enterContext(patch.object(time, "sleep", side_effect=self.advance))
        self.start = cast(Mock, self.enterContext(patch.object(self.client, "_start_claude")))
        _ = self.enterContext(patch.object(self.client, "start_command",
            return_value=subprocess.CompletedProcess(["fixture agent start"], 0, "", "")))
        _ = self.enterContext(patch.object(self.client, "readiness", side_effect=self.readiness))
        self.read = cast(Mock, self.enterContext(patch.object(self.client, "run", side_effect=self.read_screen)))
        _ = self.enterContext(patch.object(self.client, "_prompt", side_effect=self.type_prompt))
        key_transport = patch.object(self.client, "_send_keys", side_effect=self.enter_prompt)
        self.stop_key_transport = key_transport.stop
        _ = key_transport.start()
        self.addCleanup(key_transport.stop)

    def advance(self, seconds: float) -> None:
        self.assertGreater(seconds, 0)
        self.elapsed += seconds
        due = [event for event in self.events if event[0] <= self.elapsed]
        self.events = [event for event in self.events if event[0] > self.elapsed]
        for _at, action in due:
            action()

    def readiness(self, pane: str) -> herdr.WorkerReadiness:
        self.ready_panes.append(pane)
        ready = pane == "sibling:p1" or self.elapsed >= self.ready_at
        status = herdr.AgentStatus.WORKING if self.elapsed < self.working_until else herdr.AgentStatus.IDLE
        return {"agent_status": status if ready else herdr.AgentStatus.STARTING, "interactive_ready": ready}

    def read_screen(self, *arguments: str) -> str:
        self.assertIn(arguments, {("pane", "read", "destination:p1", "--source", "visible"),
                                  ("pane", "read", "destination:p1", "--source", "visible", "--format", "ansi")})
        return self.screen

    def write_turn(self, text: str, *, kind: str = "user", meta: bool = False,
                   seconds_after_launch: float = 1, blocks: bool = False) -> None:
        text = script_prompt(text)
        content: object = [{"type": "text", "text": text}] if blocks else text
        row = {"type": kind, "isMeta": meta,
               "timestamp": (self.launched_at + timedelta(seconds=seconds_after_launch)).isoformat(),
               "message": {"role": kind, "content": content}}
        with self.path.open("a") as stream:
            _ = stream.write(json.dumps(row) + "\n")

    def type_prompt(self, pane: str, text: str) -> None:
        self.typed.append((pane, text, self.elapsed))
        if self.drop_all or self.elapsed < self.drop_before:
            return
        if self.submit_on_type:
            self.write_turn(text, seconds_after_launch=self.elapsed + 1)
            self.screen = "────────\n❯ \n────────"
        elif self.turn_delay:
            self.events.append((self.elapsed + self.turn_delay,
                lambda: self.write_turn(text, seconds_after_launch=self.elapsed + 1)))
            self.screen = "────────\n❯ \n────────"
        else:
            self.screen = self.typed_screen or f"────────\n❯ {text}\n────────"

    def enter_prompt(self, pane: str, *keys: str) -> None:
        self.enters.append((pane, keys))
        if len(self.enters) == self.submit_on_enter:
            self.write_turn(self.typed[-1][1], seconds_after_launch=self.elapsed + 1)
            self.screen = "────────\n❯ \n────────"

    def submit(self, timeout_ms: int = 30_000, *, text: str = "resume the saved work") -> herdr.PromptSubmitOutcome:
        return self.client.submit_opening_prompt("destination:p1",
            herdr.OpeningPrompt(text, self.transcript), self.launched_at, timeout_ms)

    @contextmanager
    def unreadable_transcript(self, from_second: float, until_second: float) -> Generator[list[float]]:
        original_open = Path.open
        failures: list[float] = []

        @contextmanager
        def open_transcript(path: Path, mode: str = "r", buffering: int = -1, encoding: str | None = None,
                            errors: str | None = None, newline: str | None = None) -> Generator[BinaryIO | TextIO]:
            if path == self.path and mode == "rb" and from_second <= self.elapsed < until_second:
                failures.append(self.elapsed)
                raise PermissionError("scratch transcript temporarily unreadable")
            with original_open(path, mode, buffering, encoding, errors, newline) as stream:
                yield cast(BinaryIO | TextIO, stream)

        with patch.object(Path, "open", open_transcript):
            yield failures

    def test_shared_tab_lost_enter_is_retried_once_without_typing_the_prompt_twice(self) -> None:
        self.submit_on_enter = 1
        _ = self.enterContext(patch.object(self.client, "native_session", return_value=self.transcript.session_id))
        outcome = self.client.start_agent("moved-session", "destination:p1", "claude",
            ["--resume", "moved-session"], herdr.OpeningPrompt("resume the saved work", self.transcript), 30_000)
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual(cast(herdr.PromptSubmitted, outcome).process,
                         herdr.PromptRecipientProcess(23456, "fixture-prompt-recipient"))
        self.assertEqual([(pane, text) for pane, text, _at in self.typed],
                         [("destination:p1", script_prompt("resume the saved work"))])
        self.assertEqual(self.enters, [("destination:p1", ("Enter",))])
        cast(Mock, self.start).assert_called_once()
        self.assertEqual(set(self.ready_panes), {"destination:p1"})
        self.assertGreaterEqual(cast(Mock, self.read).call_count, 2)

    def test_start_waits_for_a_changing_native_registry_before_checking_the_prompt_target(self) -> None:
        for registry in ("ready after two reads", "identity changes after two reads", "target unknown once",
                         "changing until deadline", "unavailable"):
            with self.subTest(registry=registry):
                self.elapsed = 0
                self.typed.clear()
                self.enters.clear()
                _ = self.path.write_bytes(b"")
                self.submit_on_type = True
                events: list[str] = []
                requested = (herdr.SessionTranscript(self.transcript.config_dir, "before-native")
                             if registry == "identity changes after two reads" else self.transcript)
                publications: list[herdr.SessionTranscript] = []
                original_check_target = herdr.check_target

                def native_session(pane: str, kind: str, timeout: float) -> str:
                    self.assertEqual((pane, kind), ("destination:p1", "claude"))
                    self.assertGreater(timeout, 0)
                    events.append("native")
                    if registry in {"ready after two reads", "identity changes after two reads"} and events.count("native") == 3:
                        return self.transcript.session_id
                    if registry == "target unknown once":
                        return self.transcript.session_id
                    try:
                        if registry == "unavailable":
                            raise pane_reader.NativeRegistryUnavailable("fixture registry unavailable")
                        raise pane_reader.NativeRegistryChanging("fixture registry changes")
                    except pane_reader.NativeRegistryUnavailable as error:
                        raise herdr_types.HerdrFailure("fixture native identity unavailable") from error

                def check_target(*_args: object, **_kwargs: object) -> object:
                    events.append("target")
                    if registry == "target unknown once" and events.count("target") == 1:
                        return False
                    self.assertEqual(events.count("native"), 2 if registry == "target unknown once" else 3)
                    return cast(object, mock.DEFAULT)

                with (patch.object(self.client, "native_session", side_effect=native_session) as native,
                      patch.object(herdr, "check_target", side_effect=check_target, wraps=original_check_target) as target,
                      redirect_stderr(io.StringIO()) as errors):
                    outcome = self.client.start_agent("moved-session", "destination:p1", "claude",
                        ["--resume", requested.session_id],
                        herdr.OpeningPrompt("resume the saved work", requested, publications.append), 1000)
                if registry in {"ready after two reads", "identity changes after two reads", "target unknown once"}:
                    self.assertIsInstance(outcome, herdr.PromptSubmitted)
                    if registry == "target unknown once":
                        self.assertEqual(events[:4], ["native", "target", "native", "target"])
                    else:
                        self.assertEqual(native.call_count, 3)
                        self.assertEqual(events[:4], ["native", "native", "native", "target"])
                    self.assertEqual(target.call_args_list[0], call(self.transcript.session_id,
                        action="keys", place=herdr.HerdrPlace(self.client.session, "destination:p1")))
                    self.assertEqual(publications, [self.transcript])
                    self.assertEqual([(pane, text) for pane, text, _at in self.typed],
                        [("destination:p1", script_prompt("resume the saved work"))])
                    self.assertEqual(errors.getvalue(), "")
                else:
                    self.assertEqual(outcome, herdr.PromptNotSubmitted("native session is unavailable; pane retained",
                                                                     agent_started=True, state="not_sent"))
                    target.assert_not_called()
                    self.assertEqual(self.typed, [])
                    self.assertIn("native session is unavailable", errors.getvalue())
                    self.assertAlmostEqual(self.elapsed, 1.0)
                    self.assertEqual(native.call_count, 5)
                    self.assertEqual(errors.getvalue().count("native session is unavailable"), 1)

    def test_start_retries_target_evidence_after_the_composer_becomes_ready(self) -> None:
        for missing in ("registry identity", "argv"):
            with self.subTest(missing=missing):
                self.elapsed = 0
                self.typed.clear()
                self.ready_panes.clear()
                self.submit_on_type = True
                _ = self.path.write_bytes(b"")
                result = self.client.result
                native_process = pane_reader.native_process

                def process_info(*arguments: str) -> dict[str, object]:
                    if missing == "argv" and self.ready_panes and self.elapsed < 0.3:
                        foreground_test_support.write_argv(self.root / "proc", 23456, [])
                        return {"process_info": {"shell_pid": 23455, "foreground_process_group_id": 23456,
                                                "foreground_processes": [{"pid": 23456, "name": "claude"}]}}
                    foreground_test_support.write_argv(self.root / "proc", 23456, ["claude"])
                    return result(*arguments)

                def registry(pid: int, kind: str) -> pane_reader.NativeAgentProcess:
                    if missing == "registry identity" and self.ready_panes and self.elapsed < 0.3:
                        raise pane_reader.NativeRegistryChanging("pid 23456: native registry identity is unavailable")
                    return native_process(pid, kind)

                with (patch.object(self.client, "result", side_effect=process_info),
                      patch.object(pane_reader, "native_process", side_effect=registry),
                      redirect_stderr(io.StringIO()) as errors):
                    outcome = self.client.start_agent("moved-session", "destination:p1", "claude",
                        ["--resume", self.transcript.session_id],
                        herdr.OpeningPrompt("resume the saved work", self.transcript), 1000)

                self.assertIn(f"{missing} is unavailable", errors.getvalue())
                self.assertIsInstance(outcome, herdr.PromptSubmitted)
                self.assertEqual([(pane, text) for pane, text, _at in self.typed],
                                 [("destination:p1", script_prompt("resume the saved work"))])
                self.assertGreaterEqual(self.typed[0][2], 0.3)
                self.assertEqual(self.enters, [])

    def test_target_unknown_at_deadline_reports_no_typing(self) -> None:
        with patch.object(herdr, "check_target", return_value=False):
            outcome = self.submit(timeout_ms=1000)
        self.assertEqual(outcome, herdr.PromptNotSubmitted(
            "prompt target is unknown; session retained", self.screen, state="not_sent"))
        self.assertEqual(self.elapsed, 1)
        self.assertEqual((self.typed, self.enters), ([], []))

    def test_matching_turn_during_started_target_retry_confirms_submission(self) -> None:
        self.events.append((0.3, lambda: self.write_turn("resume the saved work")))
        with patch.object(herdr, "check_target", return_value=False):
            outcome = self.client.start_agent("moved-session", "destination:p1", "claude",
                ["--resume", self.transcript.session_id],
                herdr.OpeningPrompt("resume the saved work", self.transcript), 1000)
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual((self.typed, self.enters), ([], []))

    def test_started_target_checks_the_discovered_transcript_and_publishes_before_success(self) -> None:
        for matching_id in ("discovered", "requested"):
            with self.subTest(matching_id=matching_id):
                self.elapsed = 0
                self.path.unlink(missing_ok=True)
                requested = herdr.SessionTranscript(self.transcript.config_dir, "requested")
                requested_path = self.path.with_name("requested.jsonl")
                requested_path.unlink(missing_ok=True)
                publications: list[herdr.SessionTranscript] = []

                def turn() -> None:
                    self.write_turn("resume the saved work", seconds_after_launch=1)
                    if matching_id == "requested":
                        _ = self.path.rename(requested_path)

                self.events.append((0.3, turn))
                with patch.object(herdr, "check_target", return_value=False):
                    outcome = self.client.start_agent("moved-session", "destination:p1", "claude",
                        ["--resume", requested.session_id],
                        herdr.OpeningPrompt("resume the saved work", requested, publications.append), 1000)
                self.assertIsInstance(outcome, herdr.PromptSubmitted)
                self.assertEqual(publications, [self.transcript])
                self.assertEqual((self.typed, self.enters), ([], []))

    def test_started_target_refusal_reports_unsent_resume_and_manual_step(self) -> None:
        with (patch.object(herdr, "trust_claude_launch"),
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(self.client, "open_tab", return_value="destination:p1"),
              patch.object(self.client, "run_in_pane"),
              patch.object(self.client, "native_session", side_effect=herdr_types.HerdrFailure("agent argv is unavailable")),
              redirect_stderr(io.StringIO())):
            result = herdr.launch_prepared_agent("agents", herdr.NewTab("units", "unit"),
                herdr.PreparedAgentEnvironment(self.root, {}), "claude", ["--resume", self.transcript.session_id],
                herdr.OpeningPrompt("resume the saved work", self.transcript), 1000, agent="unit", client=self.client)
        self.assertIsInstance(result.outcome, herdr.PromptNotSubmitted)
        failure = cast(herdr.PromptNotSubmitted, result.outcome)
        self.assertEqual(failure.state, "not_sent")
        self.assertIn("The resume prompt was not sent.", failure.reason)
        self.assertIn("Check the retained pane and send the resume prompt by hand.", failure.reason)
        self.assertEqual(herdr.decode_prompt_outcome(herdr.encode_prompt_outcome(failure)), failure)

    def test_started_target_checks_the_first_of_two_discovered_ids(self) -> None:
        requested = herdr.SessionTranscript(self.transcript.config_dir, "requested")
        self.events.append((0.1, lambda: self.write_turn("resume the saved work")))
        publications: list[herdr.SessionTranscript] = []
        with (patch.object(self.client, "native_session", side_effect=[self.transcript.session_id, "later", "later"]),
              patch.object(herdr, "check_target", return_value=False)):
            outcome = self.client.start_agent("moved-session", "destination:p1", "claude",
                ["--resume", requested.session_id],
                herdr.OpeningPrompt("resume the saved work", requested, publications.append), 300)
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual(publications, [herdr.SessionTranscript(self.transcript.config_dir, "later")])
        self.assertEqual((self.typed, self.enters), ([], []))

    def test_ready_second_id_does_not_send_after_a_turn_under_the_first_id(self) -> None:
        requested = herdr.SessionTranscript(self.transcript.config_dir, "requested")
        text = "resume the saved work"
        self.events.append((0.1, lambda: self.write_turn(text)))
        self.submit_on_type = True
        with (patch.object(self.client, "native_session", side_effect=[self.transcript.session_id, "later"]),
              patch.object(herdr, "check_target", side_effect=[False, True, True])):
            outcome = self.client.start_agent("moved-session", "destination:p1", "claude",
                ["--resume", requested.session_id], herdr.OpeningPrompt(text, requested), 1000)
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual((self.typed, self.enters), ([], []))

    def test_missing_transcript_cannot_prove_the_prompt_unsent(self) -> None:
        opening = herdr.OpeningPrompt("resume the saved work", may_type=False)
        outcome = self.client.submit_opening_prompt("destination:p1", opening, self.launched_at, 1000)
        self.assertEqual(outcome.state, "unknown")
        self.assertEqual((self.typed, self.enters), ([], []))

    def test_new_launch_without_transcript_or_transport_is_not_sent(self) -> None:
        opening = herdr.OpeningPrompt("resume the saved work")
        outcome = self.client.submit_opening_prompt("destination:p1", opening, self.launched_at, 1000)
        self.assertEqual(outcome.state, "not_sent")
        self.assertEqual((self.typed, self.enters), ([], []))

    def test_started_transport_without_matching_turn_is_unknown(self) -> None:
        self.drop_all = True
        outcome = self.submit(timeout_ms=1000)
        self.assertEqual(outcome.state, "unknown")
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [])

    def test_unreadable_first_native_transcript_blocks_a_send_to_the_ready_second_id(self) -> None:
        requested = herdr.SessionTranscript(self.transcript.config_dir, "requested")
        self.path.mkdir()
        _ = self.path.with_name("later.jsonl").write_text("")

        def ready(_session: str, *, action: object, **_options: object) -> bool:
            return self.elapsed > 0 or action != "keys"

        with (patch.object(self.client, "native_session", side_effect=[self.transcript.session_id, "later"]),
              patch.object(herdr, "check_target", side_effect=ready)):
            outcome = self.client.start_agent("moved-session", "destination:p1", "claude",
                ["--resume", requested.session_id], herdr.OpeningPrompt("continue", requested), 1000)
        assert isinstance(outcome, herdr.PromptNotSubmitted)
        self.assertEqual(outcome.state, "not_sent")
        self.assertIn("transcript unreadable", outcome.reason)
        self.assertEqual((self.typed, self.enters), ([], []))

    def test_gate_confirms_a_turn_under_the_native_id_seen_after_publication(self) -> None:
        late = herdr.SessionTranscript(self.transcript.config_dir, "late-native")
        text = "resume the saved work"
        for turn_before_publication in (False, True):
            with self.subTest(turn_before_publication=turn_before_publication):
                publications: list[herdr.SessionTranscript] = []
                late_path = self.path.with_name(late.session_id + ".jsonl")
                late_path.unlink(missing_ok=True)

                def write_late_turn() -> None:
                    self.write_turn(text)
                    _ = self.path.rename(late_path)

                def publish(transcript: herdr.SessionTranscript) -> None:
                    publications.append(transcript)
                    if not turn_before_publication:
                        write_late_turn()

                def native(_pid: int, _kind: str) -> pane_reader.NativeAgentProcess:
                    if turn_before_publication and not late_path.exists():
                        write_late_turn()
                    session = late if late_path.exists() else self.transcript
                    return pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(session.session_id), "fixture-prompt-recipient", {})

                with patch.object(pane_reader, "native_process", side_effect=native):
                    outcome = self.client.start_agent("moved-session", "destination:p1", "claude",
                        ["--resume", self.transcript.session_id], herdr.OpeningPrompt(text, self.transcript, publish), 1000)
                self.assertIsInstance(outcome, herdr.PromptSubmitted)
                self.assertEqual(publications, [late if turn_before_publication else self.transcript])
                self.assertEqual((self.typed, self.enters), ([], []))

    def test_inaccessible_projects_directory_blocks_an_opening_send(self) -> None:
        self.submit_on_type = True
        scandir = os.scandir

        def list_projects(path: str | os.PathLike[str]) -> object:
            if Path(path) == self.transcript.config_dir / "projects":
                raise PermissionError("fixture projects directory denied")
            return scandir(path)

        with patch.object(os, "scandir", side_effect=list_projects):
            outcome = self.submit(timeout_ms=1000)
        assert isinstance(outcome, herdr.PromptNotSubmitted)
        self.assertIn("transcript unreadable", outcome.reason)
        self.assertEqual((self.typed, self.enters), ([], []))

    def test_cursor_distinguishes_missing_projects_from_an_invalid_session_id(self) -> None:
        cases = (
            (herdr.SessionTranscript(self.root / "missing", self.transcript.session_id), herdr.TranscriptReadable),
            (herdr.SessionTranscript(self.transcript.config_dir, "invalid/id"), herdr.TranscriptUnreadable),
        )
        for transcript, expected in cases:
            with self.subTest(transcript=transcript):
                cursor = herdr.TranscriptCursor(transcript, self.launched_at)
                self.assertEqual(cursor.read_turns(), [])
                self.assertIsInstance(cursor.readability, expected)

    def test_staff_publication_inherits_the_remaining_launch_deadline(self) -> None:
        from scripts.lib import operation_deadline

        budgets: list[float] = []
        self.submit_on_type = True

        def target(*_args: object, **_kwargs: object) -> bool:
            self.elapsed = max(self.elapsed, 0.25)
            return True

        def publish(_transcript: herdr.SessionTranscript) -> None:
            budgets.append(operation_deadline.remaining())

        with patch.object(herdr, "check_target", side_effect=target):
            opening = herdr.OpeningPrompt("resume the saved work", self.transcript, publish)
            outcome = self.client.start_agent("moved-session", "destination:p1", "claude",
                ["--resume", self.transcript.session_id], opening, 1000)
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual(budgets, [0.75])

    def test_failed_staff_publication_preserves_the_matching_turn_on_both_paths(self) -> None:
        text = "resume the saved work"

        def refuse(_transcript: herdr.SessionTranscript) -> None:
            self.write_turn(text)
            raise OSError("publication refused")

        for ready in (True, False):
            with self.subTest(ready=ready):
                self.elapsed = 0
                self.path.unlink(missing_ok=True)
                if not ready:
                    self.events.append((0.1, lambda: self.write_turn(text)))
                with (patch.object(herdr, "check_target", return_value=ready), redirect_stderr(io.StringIO())):
                    outcome = self.client.start_agent("moved-session", "destination:p1", "claude",
                        ["--resume", self.transcript.session_id], herdr.OpeningPrompt(text, self.transcript, refuse), 100)
                assert isinstance(outcome, herdr.PromptSubmitted)
                self.assertEqual(outcome.state, "confirmed")
                self.assertEqual(outcome.publication_error, "publication refused")
                decoded = herdr.decode_prompt_outcome(herdr.encode_prompt_outcome(outcome))
                self.assertEqual(decoded.state, "confirmed")
                self.assertEqual(decoded.publication_error, outcome.publication_error)
                self.assertEqual((self.typed, self.enters), ([], []))
        self.assertEqual((self.typed, self.enters), ([], []))

    def test_existing_resume_refusals_give_the_manual_step(self) -> None:
        for error in (herdr_types.HerdrFailure("different terminal", "wrong_target"),
                      herdr_types.HerdrFailure("start failed")):
            with (self.subTest(code=error.code), patch.object(herdr, "trust_claude_launch"),
                  patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
                  patch.object(self.client, "run_in_pane", side_effect=error if error.code else None),
                  patch.object(self.client, "_start_claude", side_effect=error),
                  redirect_stderr(io.StringIO())):
                result = herdr.launch_prepared_agent("agents", herdr.ExistingPane("destination:p1", "destination-terminal"),
                    herdr.PreparedAgentEnvironment(self.root, {}), "claude", ["--resume", self.transcript.session_id],
                    herdr.OpeningPrompt("resume the saved work", self.transcript), 1000, agent="unit", client=self.client)
            self.assertIsInstance(result.outcome, herdr.PromptNotSubmitted)
            failure = cast(herdr.PromptNotSubmitted, result.outcome)
            self.assertEqual(failure.state, "not_sent")
            self.assertIn("The resume prompt was not sent. Check the retained pane and send the resume prompt by hand.",
                          failure.reason)
            self.assertEqual((self.typed, self.enters), ([], []))

    def test_enter_retry_waits_for_target_evidence_without_retyping(self) -> None:
        self.submit_on_enter = 1
        original_check_target = herdr.check_target

        def check_target(*_args: object, **_kwargs: object) -> object:
            if 5 <= self.elapsed < 6:
                return False
            return cast(object, mock.DEFAULT)

        with patch.object(herdr, "check_target", side_effect=check_target, wraps=original_check_target):
            outcome = self.submit()
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [("destination:p1", ("Enter",))])
        self.assertGreaterEqual(self.elapsed, 6)

    def test_prompt_selects_the_registered_claude_among_foreground_candidates(self) -> None:
        agent = {"pid": 1466578, "name": "claude", "argv": ["claude"]}
        helper = {"pid": 1471981, "name": "claude", "argv": ["claude"]}
        for pid in (1466578, 1471981):
            foreground_test_support.write_argv(self.root / "proc", pid, ["claude"])
        native_process = pane_reader.native_process
        self.submit_on_type = True

        def registry(pid: int, kind: str) -> pane_reader.NativeAgentProcess:
            if pid == 1471981:
                raise pane_reader.NativeRegistryChanging("helper has no registry identity")
            return native_process(pid, kind)

        for foreground in ([helper, agent], [agent, helper]):
            with self.subTest(foreground=foreground):
                self.typed.clear()
                _ = self.path.write_bytes(b"")
                with (patch.object(pane_reader, "native_process", side_effect=registry),
                      patch.object(herdr, "prompt_recipient_process",
                                   return_value=herdr.PromptRecipientProcess(1466578, "fixture-prompt-recipient")),
                      patch.object(self.client, "result", return_value={"process_info": {
                          "shell_pid": 23455, "foreground_process_group_id": 1466578,
                          "foreground_processes": foreground}}),
                      redirect_stderr(io.StringIO())):
                    self.assertIsInstance(self.submit(timeout_ms=1000), herdr.PromptSubmitted)
                self.assertEqual(len(self.typed), 1)
                self.assertEqual(self.elapsed, 0)

    def test_opening_prompt_checks_the_foreground_group_leader_and_recipient(self) -> None:
        leader, agent = 23457, 23456
        script = Path(herdr.__file__).resolve().parents[1] / "lib/relaunch.py"
        other_script = self.root / "other/scripts/lib/relaunch.py"
        other_script.parent.mkdir(parents=True)
        other_script.touch()
        proc = self.root / "proc"
        child_process = proc / str(agent)
        child_process.mkdir(parents=True, exist_ok=True)
        parent_process = proc / str(leader)
        parent_process.mkdir()
        parent_exe = parent_process / "exe"
        parent_cmdline = parent_process / "cmdline"
        parent_stat = parent_process / "stat"
        read_bytes = Path.read_bytes
        self.submit_on_enter = 1

        def stat_line(pid: int, program: str, parent: int, start: int) -> str:
            return f"{pid} ({program}) S {parent} {leader} 23455 0 {leader} " + "0 " * 13 + f"{start}\n"

        for label, program, script_path, command, parent, recipient, accepted in (
            ("approved script", "python3", script, "run", leader, agent, True),
            ("waiting shell", "bash", script, "run", leader, agent, True),
            ("waiting shell of another package", "bash", other_script, "run", leader, agent, False),
            ("other script", "python3", other_script, "run", leader, agent, False),
            ("parent generation changes", "python3", script, "run", leader, agent, False),
            ("child generation changes", "python3", script, "run", leader, agent, False),
            ("direct parent changes", "python3", script, "run", leader, agent, False),
            ("parent execs", "python3", script, "run", leader, agent, False),
            ("other program", "editor", script, "run", leader, agent, False),
            ("other command", "python3", script, "help", leader, agent, False),
            ("other parent", "python3", script, "run", 23458, agent, False),
            ("leader as recipient", "python3", script, "run", leader, leader, False),
        ):
            with self.subTest(label=label):
                self.elapsed = 0
                self.typed.clear()
                self.enters.clear()
                _ = self.path.write_bytes(b"")
                child_stat = child_process / "stat"
                initial_child_stat = stat_line(agent, "claude", parent, 200)
                _ = child_stat.write_text(initial_child_stat)
                _ = parent_stat.write_text(stat_line(leader, program, 23455, 100))
                parent_exe.unlink(missing_ok=True)
                parent_exe.symlink_to(self.root / "bin" / program)
                wait = f"bash\0-p\0{script_path.with_name('relaunch_wait.sh')}\0python3" if program == "bash" else program
                _ = parent_cmdline.write_bytes(os.fsencode(f"{wait}\0{script_path}\0{command}\0"))
                command_reads = 0

                def read_command(path: Path) -> bytes:
                    nonlocal command_reads
                    raw = read_bytes(path)
                    if path != parent_cmdline:
                        return raw
                    command_reads += 1
                    if label == "parent generation changes":
                        _ = parent_stat.write_text(stat_line(leader, program, 23455, 100 + command_reads))
                    if label == "child generation changes":
                        _ = child_stat.write_text(stat_line(agent, "claude", parent, 200 + command_reads))
                    if label == "direct parent changes":
                        _ = child_stat.write_text(stat_line(agent, "claude", 23458, 200))
                    if label == "parent execs" and command_reads % 2 == 0:
                        return raw + b"changed-argument\0"
                    return raw

                # The pane report still shows the original supervisor command.
                info = {"process_info": {"shell_pid": 23455, "foreground_process_group_id": leader,
                    "foreground_processes": [{"pid": leader, "name": "python3", "argv": ["python3", str(script), "run"]},
                                             {"pid": agent, "argv": ["claude"]}]}}
                with (patch.dict(os.environ, {"HERDR_PLATFORM": "linux"}),
                      patch.object(pane_reader, "proc_root", return_value=proc),
                      patch.object(Path, "read_bytes", read_command),
                      patch.object(self.client, "result", return_value=info),
                      patch.object(herdr, "prompt_recipient_process",
                                   return_value=herdr.PromptRecipientProcess(recipient, "fixture-prompt-recipient")),
                      redirect_stderr(io.StringIO())):
                    outcome = self.submit(timeout_ms=6000 if accepted else 1000)
                if accepted:
                    self.assertEqual(command_reads, 6)
                    self.assertIsInstance(outcome, herdr.PromptSubmitted)
                    self.assertEqual(len(self.typed), 1)
                    self.assertEqual(self.enters, [("destination:p1", ("Enter",))])
                else:
                    self.assertEqual(outcome, herdr.PromptNotSubmitted(
                        "prompt target is unknown; session retained", self.screen, state="not_sent"))
                    self.assertEqual((self.typed, self.enters), ([], []))

    def test_opening_prompt_reports_each_retained_reason_once_across_polls(self) -> None:
        (self.root / "proc/23456/cmdline").unlink()

        def retained_process_info(*_arguments: str) -> dict[str, object]:
            foreground = [] if self.elapsed < 0.3 else [{"pid": 23456, "name": "claude"}]
            return {"process_info": {"shell_pid": 23455, "foreground_process_group_id": 23456,
                                     "foreground_processes": foreground}}

        with (patch.dict(os.environ, {"HERDR_PLATFORM": "linux", "HERDR_PROC": str(self.root / "proc")}),
              patch.object(self.client, "result", side_effect=retained_process_info) as result,
              redirect_stderr(io.StringIO()) as errors):
            outcome = self.submit(timeout_ms=10_000)

        self.assertGreater(result.call_count, 8)
        self.assertEqual(errors.getvalue().splitlines(), [
            "herdr agents:destination:p1: native session is unknown; target retained",
            "herdr agents:destination:p1: target evidence is unknown: agent argv is unavailable: "
            + "/proc read ENOENT; target retained",
        ])
        self.assertEqual(outcome, herdr.PromptNotSubmitted(
            "prompt target is unknown; session retained", self.screen, state="not_sent"))
        self.assertEqual((self.typed, self.enters), ([], []))

    def test_opening_prompt_requires_a_fresh_empty_composer(self) -> None:
        empty = self.screen
        text = "resume the saved work"
        self.submit_on_type = True
        original_check = herdr.check_target
        for screen in ("loading", f"────────\n❯ {script_prompt(text)}\n────────"):
            with self.subTest(screen=screen):
                self.screen = empty
                self.elapsed = 0
                self.typed.clear()
                _ = self.path.write_bytes(b"")

                def check(*_args: object, **_kwargs: object) -> object:
                    if self.elapsed == 0:
                        self.screen = screen
                        return False
                    return cast(object, mock.DEFAULT)

                with patch.object(herdr, "check_target", side_effect=check, wraps=original_check):
                    outcome = self.submit(timeout_ms=1000, text=text)
                self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
                self.assertEqual((self.typed, self.enters), ([], []))

    def test_opening_prompt_requires_a_fresh_matching_draft_before_enter(self) -> None:
        self.submit_on_enter = 1
        composer = self.client.composer

        def cleared(pane: str) -> herdr.ComposerInput | herdr.NoComposer:
            if self.elapsed >= 5:
                self.screen = "────────\n❯ \n────────"
            return composer(pane)

        with patch.object(self.client, "composer", side_effect=cleared):
            self.assertIsInstance(self.submit(timeout_ms=6000), herdr.PromptNotSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [])

    def test_empty_composer_in_gate_prevents_enter_on_a_later_matching_draft(self) -> None:
        composer = self.client.composer

        def gate_composer(pane: str) -> herdr.ComposerInput | herdr.NoComposer:
            if 5 <= self.elapsed < 6:
                return herdr.ComposerInput("")
            return composer(pane)

        with patch.object(self.client, "composer", side_effect=gate_composer):
            self.assertIsInstance(self.submit(timeout_ms=16_000), herdr.PromptNotSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [])

    def test_composer_read_precedes_terminal_recipient_and_idle_checks(self) -> None:
        events: list[str] = []
        composer = self.client.composer
        row = self.client.pane_row

        def observed_composer(pane: str) -> herdr.ComposerInput | herdr.NoComposer:
            events.clear()
            events.append("composer")
            return composer(pane)

        def observed_row(pane: str) -> pane_reader.PaneIdentity | pane_reader.NoPane:
            events.append("terminal")
            return row(pane)

        def recipient(_session: str) -> herdr.PromptRecipientProcess:
            events.append("recipient")
            return herdr.PromptRecipientProcess(23456, "fixture-prompt-recipient")

        def readiness(pane: str) -> herdr.WorkerReadiness:
            events.append("idle")
            return self.readiness(pane)

        def transport(pane: str, text: str) -> None:
            self.assertEqual(events, ["composer", "terminal", "recipient", "idle"])
            self.type_prompt(pane, text)

        self.submit_on_type = True
        with (patch.object(self.client, "composer", side_effect=observed_composer),
              patch.object(self.client, "pane_row", side_effect=observed_row),
              patch.object(herdr, "prompt_recipient_process", side_effect=recipient),
              patch.object(self.client, "readiness", side_effect=readiness),
              patch.object(self.client, "_prompt", side_effect=transport)):
            self.assertIsInstance(self.submit(), herdr.PromptSubmitted)

    def test_first_prompt_retry_refuses_a_new_recipient_or_terminal(self) -> None:
        original = herdr.PromptRecipientProcess(23456, "fixture-prompt-recipient")
        replacement = herdr.PromptRecipientProcess(23457, "replacement")
        process_info = self.client.result
        for changed in ("recipient", "terminal"):
            with self.subTest(changed=changed):
                self.elapsed = 0
                self.typed.clear()
                _ = self.path.write_bytes(b"")
                self.submit_on_type = True

                def recipient(_session: str) -> herdr.PromptRecipientProcess:
                    return replacement if changed == "recipient" and self.elapsed else original

                def panes() -> list[pane_reader.PaneIdentity]:
                    terminal = "replacement" if changed == "terminal" and self.elapsed else "destination-terminal"
                    return [{"pane_id": "destination:p1", "terminal_id": terminal, "label": None,
                             "session_id": self.transcript.session_id, "workspace_id": "destination"}]

                def result(*arguments: str) -> dict[str, object]:
                    if self.elapsed == 0:
                        raise herdr_types.HerdrFailure("foreground temporarily unavailable")
                    return process_info(*arguments)

                with (patch.object(herdr, "prompt_recipient_process", side_effect=recipient),
                      patch.object(self.client, "panes", side_effect=panes),
                      patch.object(self.client, "result", side_effect=result),
                      redirect_stderr(io.StringIO())):
                    outcome = self.submit(timeout_ms=1000)
                self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
                reason = "recipient changed" if changed == "recipient" else "terminal identity changed"
                self.assertIn(reason, cast(herdr.PromptNotSubmitted, outcome).reason)
                self.assertEqual((self.typed, self.enters), ([], []))

    def test_failed_opening_command_record_starts_no_transport_attempt(self) -> None:
        from scripts.lib import script_prompts

        transport = type(self.client)._prompt.__get__(self.client)  # pyright: ignore[reportPrivateUsage]
        with (patch.object(self.client, "_prompt", wraps=transport),
              patch.object(script_prompts, "prepare_record", side_effect=OSError("record failed"))):
            outcome = self.submit(text="/resume")
        self.assertEqual(outcome, herdr.PromptNotSubmitted("record failed", self.screen, state="not_sent"))
        self.assertEqual((self.typed, self.enters), ([], []))

    def test_opening_target_query_uses_the_remaining_launch_time(self) -> None:
        self.submit_on_type = True
        commands: list[float] = []

        def run(*arguments: str) -> str:
            if arguments[:2] == ("pane", "process-info"):
                self.elapsed = 0.95
                return type(self.client).run(self.client, *arguments)
            return self.read_screen(*arguments)

        def program(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            commands.append(timeout)
            payload = {"result": {"process_info": {"shell_pid": 23455, "foreground_process_group_id": 23456,
                "foreground_processes": [{"pid": 23456, "name": "claude", "argv": ["claude"]}]}}}
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

        with (patch.object(self.client, "result", wraps=type(self.client).result.__get__(self.client)),
              patch.object(self.client, "run", side_effect=run),
              patch.object(pane_reader, "run_program", side_effect=program)):
            self.assertIsInstance(self.submit(timeout_ms=1000), herdr.PromptSubmitted)
        self.assertEqual(len(commands), 1)
        self.assertAlmostEqual(commands[0], 0.05)

    def test_opening_prompt_refuses_an_unregistered_foreground_group_leader(self) -> None:
        expected = pane_reader.native_process
        self.submit_on_type = True
        foreground_test_support.write_argv(self.root / "proc", 23457, ["claude"])

        def registry(pid: int, kind: str) -> pane_reader.NativeAgentProcess:
            if pid != 23456:
                raise pane_reader.NativeRegistryChanging("unregistered")
            return expected(pid, kind)

        with (patch.object(pane_reader, "native_process", side_effect=registry),
              patch.object(self.client, "result", return_value={"process_info": {
                  "shell_pid": 23455, "foreground_process_group_id": 23457,
                  "foreground_processes": [{"pid": pid, "name": "claude", "argv": ["claude"]}
                                           for pid in (23456, 23457)]}}),
              redirect_stderr(io.StringIO())):
            self.assertIsInstance(self.submit(timeout_ms=1000), herdr.PromptNotSubmitted)
        self.assertEqual(self.typed, [])

    def test_opening_prompt_accepts_a_registered_leader_with_an_unregistered_helper(self) -> None:
        self.submit_on_type = True
        expected = pane_reader.native_process
        foreground_test_support.write_argv(self.root / "proc", 23457, ["claude"])

        def registry(pid: int, kind: str) -> pane_reader.NativeAgentProcess:
            if pid != 23456:
                raise pane_reader.NativeRegistryChanging("unregistered helper")
            return expected(pid, kind)

        with (patch.object(pane_reader, "native_process", side_effect=registry),
              patch.object(self.client, "result", return_value={"process_info": {
                  "shell_pid": 23455, "foreground_process_group_id": 23456,
                  "foreground_processes": [{"pid": pid, "name": "claude", "argv": ["claude"]}
                                           for pid in (23456, 23457)]}})):
            self.assertIsInstance(self.submit(), herdr.PromptSubmitted)
        self.assertEqual(len(self.typed), 1)

    def test_opening_prompt_uses_the_codex_composer_with_a_wrapped_footer(self) -> None:
        pane = "destination:p1"
        text = "resume the saved work"
        self.screen = (
            "› Reply with ready. Do not use tools.\n\n"
            "• ready\n\n"
            "› \x1b[2mAsk Codex to do anything\x1b[0m\n\n"
            "  pilot-director unit for pilot-showrunner |\n"
            "  ~/worktrees/claude/pilot-director/worktree | pilot-\n"
            "  director…\n"
            "  ← for agents · ? for shortcuts             ⚠ 1 warning · f2 to view"
        )
        info = {"shell_pid": 23455, "foreground_process_group_id": 23456,
                "foreground_processes": [{"pid": 23456, "argv": ["codex"]}]}
        foreground_test_support.write_reply_argv(self.root / "proc", {"process_info": info})
        native = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(self.transcript.session_id), "codex-start", {})

        def result(*arguments: str) -> dict[str, object]:
            if arguments == ("agent", "get", pane):
                return {"agent": {"agent_status": "done", "interactive_ready": True}}
            self.assertEqual(arguments, ("pane", "process-info", "--pane", pane))
            return {"process_info": info}

        def readiness(target: str) -> herdr.WorkerReadiness:
            return type(self.client).readiness(self.client, target)

        self.submit_on_type = True
        with (patch.object(self.client, "result", side_effect=result),
              patch.object(self.client, "readiness", side_effect=readiness),
              patch.object(pane_reader, "native_process", return_value=native),
              patch.object(herdr, "prompt_recipient_process",
                           return_value=herdr.PromptRecipientUnavailable("no Claude registry entry")) as registry):
            outcome = self.client.submit_opening_prompt(
                pane, herdr.OpeningPrompt(text, self.transcript, codex=True), self.launched_at, 1000)
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual(self.typed, [(pane, script_prompt(text), 0)])
        self.assertEqual(self.enters, [])
        registry.assert_not_called()

    def codex_worker_row(self, kind: Literal["worker", "test_worker"]) -> staff.StaffRow:
        return staff.StaffRow(
            staff.native_id(fixture_runtime_id("codex-worker")), kind, "fixture-worker",
            staff.ReportsTo(staff.native_id(fixture_runtime_id("codex-parent"))),
            current_session=staff.StaffId(self.transcript.session_id),
        )

    def test_codex_placeholder_must_fill_the_composer(self) -> None:
        for full, prefix in (("Ask Codex to do anything", "Ask Codex to do any"),
                             ("Ask a follow-up question", "Ask a follow-up ques")):
            for hint in (full, f"\x1b[2m{full}\x1b[0m", f"\x1b[2m{prefix}…\x1b[0m",
                         f"\x1b[2m{prefix}\x1b[0m…", f"{prefix}…"):
                with self.subTest(hint=hint):
                    self.screen = f"↓ Back to bottom\n\n› {hint}\n\n  model"
                    self.assertEqual(self.client.composer("destination:p1", codex=True), herdr.ComposerInput(""))
        self.screen = "↓ Back to bottom\n\n› \x1b[2m…\x1b[0m\n\n  model"
        self.assertEqual(self.client.composer("destination:p1", codex=True), herdr.ComposerInput("…"))
        for draft in ("…", "Ask Codex", "Ask Codex to do anything else", "Ask Codex…\n   keep this",
                      "Ask a follow-up", "Ask a follow-up question…", "Ask a follow-up question now",
                      "Ask a follow-up ques…\n   keep this"):
            with self.subTest(draft=draft):
                self.screen = f"↓ Back to bottom\n\n› {draft}\n\n  model"
                self.assertEqual(self.client.composer("destination:p1", codex=True),
                                 herdr.ComposerInput(draft.replace("\n   ", "\n")))

    def test_codex_opening_retains_an_indented_draft_after_a_blank_row(self) -> None:
        pane = "destination:p1"
        self.screen = "› \n   \n   unsent Codex text\n\n  model"
        state = self.client.prompt_input_state(pane)
        self.assertIsInstance(state, herdr.PromptInputNotReady)
        with (patch.object(self.client, "readiness", return_value={
                  "codex": True, "agent_status": herdr.AgentStatus.IDLE, "interactive_ready": True}),
              patch.object(staff, "local_by_current_session", return_value=self.codex_worker_row("test_worker"))):
            state = self.client.prompt_input_state(pane)
        assert isinstance(state, herdr.PromptInputNotReady)
        self.assertEqual(state.reason, "destination composer holds a draft")

    def test_codex_key_guard_retains_an_unsent_draft_for_regular_and_test_workers(self) -> None:
        pane = "destination:p1"
        self.screen = "› unsent Codex text\n\n  model"
        info = {"shell_pid": 23455, "foreground_process_group_id": 23456,
                "foreground_processes": [{"pid": 23456, "argv": ["codex"]}]}
        native = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(self.transcript.session_id), "codex-start", {})
        foreground_test_support.write_reply_argv(self.root / "proc", {"process_info": info})
        place = herdr.HerdrPlace(self.client.session, pane)
        with (patch.object(self.client, "result", return_value={"process_info": info}),
              patch.object(pane_reader, "native_process", return_value=native),
              patch.object(staff, "local_by_current_session", return_value=self.codex_worker_row("worker")) as member):
            with self.assertRaisesRegex(herdr_types.HerdrFailure, "would overwrite unsaved input") as failure:
                _ = herdr.check_target(self.transcript.session_id, action="keys", place=place, client=self.client)
            self.assertIs(type(failure.exception), herdr_types.HerdrFailure)
            self.assertEqual(failure.exception.code, "wrong_target")
            member.return_value = self.codex_worker_row("test_worker")
            with self.assertRaisesRegex(herdr.CodexInputOccupied, "would overwrite unsaved input"):
                _ = herdr.check_target(self.transcript.session_id, action="keys", place=place, client=self.client)

    def test_codex_opening_does_not_follow_a_replacement_recipient(self) -> None:
        pane = "destination:p1"
        self.screen = "› "
        self.ready_at = 1
        info = {"shell_pid": 23455, "foreground_process_group_id": 23456,
                "foreground_processes": [{"pid": 23456, "argv": ["codex"]}]}
        foreground_test_support.write_reply_argv(self.root / "proc", {"process_info": info})
        recipient = herdr.ClaimedPromptRecipient("destination-terminal",
            herdr.PromptRecipientProcess(23456, "old-start"), herdr.AgentProcessIdentity(23456, 123))
        replacement = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(self.transcript.session_id), "new-start", {})
        opening = herdr.OpeningPrompt("resume the saved work", self.transcript, codex=True, claimed_recipient=recipient)
        with (patch.object(self.client, "result", return_value={"process_info": info}),
              patch.object(pane_reader, "native_process", return_value=replacement)):
            result = self.client.submit_opening_prompt(pane, opening, self.launched_at, 2000)
        assert isinstance(result, herdr.PromptNotSubmitted)
        self.assertIn("recipient changed", result.reason)
        self.assertEqual(self.typed, [])
        self.assertEqual(self.enters, [])

    def test_codex_opening_refuses_a_confirmed_pid_change_only_for_a_test_role(self) -> None:
        pane = "destination:p1"
        self.screen = "› "
        self.submit_on_type = True
        generation = herdr.AgentProcessIdentity(23456, 123)
        recipient = herdr.ClaimedPromptRecipient("destination-terminal",
            herdr.PromptRecipientProcess(generation.pid, "saved-start"), generation)
        native = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(self.transcript.session_id), "saved-start", {})
        real = staff.StaffRow(staff.native_id(fixture_runtime_id("codex-showrunner")), "showrunner",
                              "i1716-fixture-showrunner", staff.StaffRoot(),
                              current_session=staff.StaffId(self.transcript.session_id))
        test = replace(real, kind="test_showrunner", name="fixture-test-showrunner")
        allow_recovery = False
        for pid in (23456, 23457):
            foreground_test_support.write_argv(self.root / "proc", pid, ["codex"])

        def pane_info(*_arguments: str) -> dict[str, object]:
            pid = generation.pid if allow_recovery and self.elapsed > 0 else 23457
            return {"process_info": {"shell_pid": 23455, "foreground_process_group_id": pid,
                                     "foreground_processes": [{"pid": pid, "argv": ["codex"]}]}}

        opening = herdr.OpeningPrompt("resume the saved work", self.transcript, codex=True, claimed_recipient=recipient)
        with (patch.object(self.client, "result", side_effect=pane_info),
              patch.object(self.client, "pane_agent_process", return_value=herdr.AgentProcessIdentity(23457, 124)) as process,
              patch.object(staff, "local_by_current_session", return_value=real) as owner,
              patch.object(pane_reader, "native_process", return_value=native)):
            retained = self.client.submit_opening_prompt(pane, opening, self.launched_at, 2000)
            assert isinstance(retained, herdr.PromptNotSubmitted)
            self.assertEqual(retained.reason, "prompt target is unknown; session retained")
            self.assertGreaterEqual(self.elapsed, 2)
            self.assertEqual(self.typed, [])
            self.assertEqual(self.enters, [])
            process.assert_not_called()

            self.elapsed = 0
            owner.return_value = test
            refused = self.client.submit_opening_prompt(pane, opening, self.launched_at, 2000)
            assert isinstance(refused, herdr.PromptNotSubmitted)
            self.assertIn("recipient changed", refused.reason)
            self.assertEqual(self.elapsed, 0)
            self.assertEqual(self.typed, [])
            self.assertEqual(self.enters, [])
            process.return_value = generation
            allow_recovery = True
            outcome = self.client.submit_opening_prompt(pane, opening, self.launched_at, 2000)
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertGreater(self.typed[0][2], 0)

    def test_codex_opening_reports_the_recipient_read_failure(self) -> None:
        self.screen = "› "
        opening = herdr.OpeningPrompt("resume the saved work", self.transcript, codex=True)
        with patch.object(self.client, "result", side_effect=herdr_types.HerdrFailure("fixture process table is unavailable")):
            result = self.client.submit_opening_prompt("destination:p1", opening, self.launched_at, 1000)
        assert isinstance(result, herdr.PromptNotSubmitted)
        self.assertIn("fixture process table is unavailable", result.reason)
        self.assertEqual(self.typed, [])

    def test_codex_opening_retries_enter_and_waits_for_the_receipt(self) -> None:
        pane = "destination:p1"
        self.screen = "› "
        info = {"shell_pid": 23455, "foreground_process_group_id": 23456,
                "foreground_processes": [{"pid": 23456, "argv": ["codex"]}]}
        native = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(self.transcript.session_id), "codex-start", {})
        foreground_test_support.write_reply_argv(self.root / "proc", {"process_info": info})

        def leave_draft(target: str, text: str) -> None:
            self.typed.append((target, text, self.elapsed))
            self.screen = f"› {text}"

        def enter(target: str, *keys: str) -> None:
            self.enters.append((target, keys))
            self.screen = "› "
            self.events.append((self.elapsed + 1, lambda: self.write_turn(self.typed[0][1])))

        opening = herdr.OpeningPrompt("resume the saved work", self.transcript, codex=True)
        with (patch.object(self.client, "result", return_value={"process_info": info}),
              patch.object(pane_reader, "native_process", return_value=native),
              patch.object(self.client, "_prompt", side_effect=leave_draft),
              patch.object(self.client, "_send_keys", side_effect=enter)):
            result = self.client.submit_opening_prompt(pane, opening, self.launched_at, 8000)
        self.assertIsInstance(result, herdr.PromptSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [(pane, ("Enter",))])
        self.assertGreaterEqual(self.elapsed, 6)

    def test_restart_retries_a_codex_rollout_that_changed_during_the_strict_read(self) -> None:
        home = self.root / ".codex"
        identity = self.transcript.session_id
        rollout = home / "sessions" / f"rollout-{identity}.jsonl"
        rollout.parent.mkdir(parents=True)
        at = self.launched_at.isoformat()
        header = {"type": "session_meta", "timestamp": at, "payload": {"id": identity}}
        turn = {"type": "turn_context", "timestamp": at, "payload": {"model": "gpt-6-astra", "effort": "high"}}
        _ = rollout.write_text(json.dumps(header) + "\n" + json.dumps(turn) + "\n")
        pane, terminal = "destination:p1", "destination-terminal"
        native = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "codex-start", {"CODEX_HOME": str(home)})
        launch = herdr.ForegroundLaunch(native, 23456, str(self.root), ["codex"])
        real_open = transcripts.open_transcript
        reads = 0

        @contextmanager
        def append_on_first_read(path: Path, *, decode_timeout: float | None = None) -> Generator[BinaryIO]:
            nonlocal reads
            reads += 1
            if reads == 1:
                with path.open("a", encoding="utf-8") as output:
                    _ = output.write(json.dumps(turn) + "\n")
            with real_open(path, decode_timeout=decode_timeout) as stream:
                yield stream

        settings = models_registry.LaunchSettings("codex", "gpt-6-astra", "high", "")
        with (patch.object(self.client, "command_footer", return_value=("  gpt-6-as…",)),
              patch.object(self.client, "native_pane_process", return_value=native),
              patch.object(self.client, "foreground_launch", return_value=launch),
              patch.object(accounts, "session_started_at", return_value=self.launched_at),
              patch.object(transcripts, "open_transcript", side_effect=append_on_first_read)):
            restart.verify_live_pane_profile(self.client, pane, identity, settings, terminal=terminal,
                                             owner_kind="test_unit")
        self.assertEqual(reads, 2)

    def test_restart_proves_the_codex_profile_when_the_footer_shows_no_model(self) -> None:
        home = self.root / ".codex"
        identity = self.transcript.session_id
        rollout = home / "sessions" / f"rollout-{identity}.jsonl"
        rollout.parent.mkdir(parents=True)
        at = self.launched_at.isoformat()
        pane, terminal = "destination:p1", "destination-terminal"
        native = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "codex-start", {"CODEX_HOME": str(home)})
        launch = herdr.ForegroundLaunch(native, 23456, str(self.root), ["codex"])
        settings = models_registry.LaunchSettings("codex", "gpt-6-astra", "high", "")
        for footer, model, proved in (
            (("  Status line unavailable",), "gpt-6-astra", True),
            (("  Status line timed out · /statusline",), "gpt-6-astra", True),
            ((), "gpt-6-astra", True),
            (("  Status line unavailable",), "gpt-6.2-sol", False),
            (("  gpt-6.2-sol high",), "gpt-6-astra", False),
        ):
            rows = ({"type": "session_meta", "timestamp": at, "payload": {"id": identity}},
                    {"type": "turn_context", "timestamp": at, "payload": {"model": model, "effort": "high"}})
            _ = rollout.write_text("".join(json.dumps(row) + "\n" for row in rows))
            with (self.subTest(footer=footer, model=model),
                  patch.object(self.client, "command_footer", return_value=footer),
                  patch.object(self.client, "native_pane_process", return_value=native),
                  patch.object(self.client, "foreground_launch", return_value=launch),
                  patch.object(accounts, "session_started_at", return_value=self.launched_at),
                  nullcontext() if proved else self.assertRaisesRegex(ValueError, "the live profile does not match")):
                restart.verify_live_pane_profile(self.client, pane, identity, settings, terminal=terminal,
                                                 owner_kind="test_producer")

    def test_restart_retries_a_codex_rollout_with_a_partial_record(self) -> None:
        home = self.root / ".codex"
        identity = self.transcript.session_id
        rollout = home / "sessions" / f"rollout-{identity}.jsonl"
        rollout.parent.mkdir(parents=True)
        at = self.launched_at.isoformat()
        header = {"type": "session_meta", "timestamp": at, "payload": {"id": identity}}
        turn = {"type": "turn_context", "timestamp": at, "payload": {"model": "gpt-6-astra", "effort": "high"}}
        header_line = json.dumps(header) + "\n"
        contents = header_line + json.dumps(turn) + "\n"
        pane, terminal = "destination:p1", "destination-terminal"
        native = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "codex-start", {"CODEX_HOME": str(home)})
        launch = herdr.ForegroundLaunch(native, 23456, str(self.root), ["codex"])
        real_open = transcripts.open_transcript
        for offset in (20, len(header_line) + 20):
            with self.subTest(offset=offset):
                _ = rollout.write_text(contents[:offset])
                reads = 0

                @contextmanager
                def count_reads(path: Path, *, decode_timeout: float | None = None) -> Generator[BinaryIO]:
                    nonlocal reads
                    reads += 1
                    with real_open(path, decode_timeout=decode_timeout) as stream:
                        yield stream

                def finish_record(_seconds: float) -> None:
                    with rollout.open("a", encoding="utf-8") as output:
                        _ = output.write(contents[offset:])

                settings = models_registry.LaunchSettings("codex", "gpt-6-astra", "high", "")
                with (patch.object(self.client, "command_footer", return_value=("  gpt-6-as…",)),
                      patch.object(self.client, "native_pane_process", return_value=native),
                      patch.object(self.client, "foreground_launch", return_value=launch),
                      patch.object(accounts, "session_started_at", return_value=self.launched_at),
                      patch.object(transcripts, "open_transcript", side_effect=count_reads),
                      patch.object(time, "sleep", side_effect=finish_record)):
                    restart.verify_live_pane_profile(self.client, pane, identity, settings, terminal=terminal,
                                                     owner_kind="test_unit")
                self.assertEqual(reads, 2)

    def test_opening_prompt_respects_a_codex_childs_terminal_input(self) -> None:
        self.submit_on_type = True
        info = {"process_info": {"shell_pid": 23455, "foreground_process_group_id": 23456,
                                 "foreground_processes": [
                                     {"pid": 23456, "argv": ["codex"]},
                                     {"pid": 23457, "argv": ["hook"]},
                                 ]}}
        foreground_test_support.write_reply_argv(self.root / "proc", info)
        native = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(self.transcript.session_id), "fixture-start", {})
        for holds_terminal, replaced in ((True, False), (False, True), (False, False)):
            with self.subTest(holds_terminal=holds_terminal, replaced=replaced):
                self.elapsed = 0
                self.typed.clear()
                self.screen = "› \x1b[2mAsk Codex to do anything\x1b[0m"
                device = pane_reader.StdinCharacterDevice(3) if holds_terminal else pane_reader.NonTerminalStdin.PROVED
                replacement = pane_reader.NativeAgentProcess(native.identity, "replacement-start", {}) if replaced else native
                with (patch.object(pane_reader, "_PLATFORM", "linux"),
                      patch.object(pane_reader, "linux_process_stat", return_value=["S", "23456", "0", "0", "3"]),
                      patch.object(pane_reader, "_stdin_device", return_value=device) as stdin,
                      patch.object(pane_reader, "native_process", side_effect=(native, replacement, replacement)),
                      patch.object(self.client, "readiness", return_value={"codex": True,
                          "agent_status": herdr.AgentStatus.DONE, "interactive_ready": True}),
                      patch.object(self.client, "result", return_value=info)):
                    outcome = self.submit()
                stdin.assert_called_once_with(23457, darwin=False)
                if holds_terminal:
                    assert isinstance(outcome, herdr.PromptNotSubmitted)
                    self.assertIn("terminal held by hook", outcome.reason)
                    self.assertEqual(self.typed, [])
                elif replaced:
                    assert isinstance(outcome, herdr.PromptNotSubmitted)
                    self.assertIn("recipient changed", outcome.reason)
                    self.assertEqual(self.typed, [])
                else:
                    self.assertIsInstance(outcome, herdr.PromptSubmitted)
                    self.assertEqual(len(self.typed), 1)

    def test_opening_prompt_refuses_two_registered_candidates(self) -> None:
        self.submit_on_type = True
        candidates = [{"pid": pid, "name": "claude", "argv": ["claude"]} for pid in (23456, 23457)]
        foreground_test_support.write_argv(self.root / "proc", 23457, ["claude"])
        records = [{"pid": pid, "procStart": str(pid), "sessionId": self.transcript.session_id}
                   for pid in (23456, 23457)]
        for ambiguous_registry in (False, True):
            with self.subTest(ambiguous_registry=ambiguous_registry):
                self.elapsed = 0
                recipient_lookup = (patch.object(herdr, "prompt_recipient_process", wraps=PROMPT_RECIPIENT_PROCESS)
                                    if ambiguous_registry else nullcontext())
                with (patch.object(self.client, "result", return_value={"process_info": {
                          "shell_pid": 23455, "foreground_process_group_id": 23456,
                          "foreground_processes": candidates}}),
                      patch.object(sessions, "running_sessions", return_value=records),
                      recipient_lookup,
                      redirect_stderr(io.StringIO())):
                    self.assertIsInstance(self.submit(timeout_ms=1000), herdr.PromptNotSubmitted)
                self.assertEqual((self.typed, self.enters), ([], []))

    def test_transcript_read_cannot_use_stale_terminal_idle_or_composer_evidence(self) -> None:
        real_read = herdr.TranscriptCursor.read_turns
        real_check = herdr.check_target
        for change in ("terminal", "idle", "composer"):
            with self.subTest(change=change):
                self.elapsed = 0
                self.working_until = 0
                self.screen = "────────\n❯ \n────────"
                terminal = "destination-terminal"

                def read(cursor: herdr.TranscriptCursor) -> list[tuple[datetime, dict[str, object]]]:
                    nonlocal terminal
                    if self.elapsed > 0:
                        if change == "terminal":
                            terminal = "replacement"
                        elif change == "idle":
                            self.working_until = 10
                        else:
                            self.screen = "────────\n❯ operator draft\n────────"
                    return real_read(cursor)

                def panes() -> list[dict[str, str]]:
                    return [{"pane_id": "destination:p1", "terminal_id": terminal}]

                def check(*_args: object, **_kwargs: object) -> object:
                    return False if self.elapsed == 0 else cast(object, mock.DEFAULT)

                with (patch.object(self.client, "panes", side_effect=panes),
                      patch.object(herdr.TranscriptCursor, "read_turns", read),
                      patch.object(herdr, "check_target", wraps=real_check, side_effect=check),
                      redirect_stderr(io.StringIO())):
                    outcome = self.submit(timeout_ms=1000)
                self.assertEqual(cast(herdr.PromptNotSubmitted, outcome).state, "not_sent")
                self.assertEqual((self.typed, self.enters), ([], []))

    def test_opening_prompt_rechecks_idle_after_target_retry(self) -> None:
        original_check = herdr.check_target

        def check(*_args: object, **_kwargs: object) -> object:
            if self.typed and self.working_until == 0:
                self.working_until = 30
                return False
            return cast(object, mock.DEFAULT)

        with patch.object(herdr, "check_target", side_effect=check, wraps=original_check):
            self.assertIsInstance(self.submit(timeout_ms=16_000), herdr.PromptNotSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [])

    def test_opening_prompt_checks_composer_after_command_preparation(self) -> None:
        from scripts.lib import script_prompts

        prepare_record = script_prompts.prepare_record

        def prepare(pane: str, text: str, *, deadline: float) -> script_prompts.PreparedRecord:
            self.assertEqual(deadline, 1)
            self.screen = "────────\n❯ /resume\n────────"
            return prepare_record(pane, text, deadline=deadline)

        self.submit_on_type = True
        with patch.object(script_prompts, "prepare_record", side_effect=prepare):
            self.assertIsInstance(self.submit(timeout_ms=1000, text="/resume"), herdr.PromptNotSubmitted)
        self.assertEqual((self.typed, self.enters), ([], []))

    def test_turn_during_opening_record_preparation_stops_the_send(self) -> None:
        from scripts.lib import script_prompts

        prepare_record = script_prompts.prepare_record

        def prepare(pane: str, text: str, *, deadline: float) -> script_prompts.PreparedRecord:
            self.write_turn(text)
            return prepare_record(pane, text, deadline=deadline)

        with patch.object(script_prompts, "prepare_record", side_effect=prepare):
            self.assertIsInstance(self.submit(text="/resume"), herdr.PromptSubmitted)
        self.assertEqual((self.typed, self.enters), ([], []))
        self.assertFalse(script_prompts.typed_by_script("destination:p1", "/resume"))

    def test_opening_record_lock_stops_with_fifty_milliseconds_left(self) -> None:
        from scripts.lib import script_prompts

        def ready(pane: str) -> herdr.WorkerReadiness:
            self.elapsed = 0.95
            return self.readiness(pane)

        def wait_for_lock(_read: object, _write: object, _errors: object, seconds: float) -> tuple[list[int], list[int], list[int]]:
            self.advance(seconds)
            return [], [], []

        with (script_prompts.locked(), patch.object(self.client, "readiness", side_effect=ready),
              patch.object(select, "select", side_effect=wait_for_lock)):
            outcome = self.submit(timeout_ms=1000, text="/resume")
        self.assertEqual(outcome, herdr.PromptNotSubmitted("script prompt record lock deadline elapsed",
                                                          self.screen, state="not_sent"))
        self.assertEqual((self.typed, self.enters), ([], []))
        self.assertAlmostEqual(self.elapsed, 1)

    def test_declined_opening_command_removes_only_its_unsent_record(self) -> None:
        from scripts.lib import script_prompts

        script_prompts.record("sibling:p1", "/resume")
        with patch.object(herdr, "check_target", return_value=False):
            outcome = self.submit(timeout_ms=1000, text="/resume")
        self.assertEqual(cast(herdr.PromptNotSubmitted, outcome).state, "not_sent")
        self.assertFalse(script_prompts.typed_by_script("destination:p1", "/resume"))
        self.assertTrue(script_prompts.typed_by_script("sibling:p1", "/resume"))
        self.assertEqual((self.typed, self.enters), ([], []))

    def test_slash_record_exists_at_transport_entry_and_is_removed_if_no_process_starts(self) -> None:
        from scripts.lib import script_prompts

        run = type(self.client).run
        prompt = type(self.client)._prompt.__get__(self.client)  # pyright: ignore[reportPrivateUsage]
        for refusal in ("deadline", "executable"):
            with self.subTest(refusal=refusal):
                self.elapsed = 0

                def read_or_transport(*args: str) -> str:
                    if args[:2] != ("agent", "prompt"):
                        return self.read_screen(*args)
                    self.assertTrue(script_prompts.typed_by_script("destination:p1", "/resume"))
                    if refusal == "deadline":
                        self.elapsed = 1
                    return run(self.client, *args)

                def idle(pane: str) -> herdr.WorkerReadiness:
                    self.assertFalse(script_prompts.typed_by_script(pane, "/resume"))
                    return self.readiness(pane)

                with (patch.object(self.client, "readiness", side_effect=idle),
                      patch.object(self.client, "run", side_effect=read_or_transport),
                      patch.object(self.client, "_prompt", wraps=prompt)):
                    outcome = self.submit(timeout_ms=1000, text="/resume")
                self.assertEqual(cast(herdr.PromptNotSubmitted, outcome).state, "not_sent")
                self.assertNotIn("prompt transport attempts", cast(herdr.PromptNotSubmitted, outcome).reason)
                self.assertFalse(script_prompts.typed_by_script("destination:p1", "/resume"))

    def test_nul_byte_opening_prompt_leaves_no_record(self) -> None:
        from scripts.lib import conf, script_prompts

        prompt = type(self.client)._prompt  # pyright: ignore[reportPrivateUsage]
        run = type(self.client).run

        def read_or_transport(*args: str) -> str:
            return run(self.client, *args) if args[:2] == ("agent", "prompt") else self.read_screen(*args)

        text = "/resume with\x00nul"
        for at_capacity in (False, True):
            with self.subTest(at_capacity=at_capacity):
                with (patch.object(self.client, "_prompt", wraps=prompt.__get__(self.client)),
                      patch.object(self.client, "run", side_effect=read_or_transport),
                      patch.object(conf.ConfigRead, "whole", return_value=1)):
                    if at_capacity:
                        script_prompts.record("sibling:p1", "/resume")
                    outcome = self.submit(text=text)
                assert isinstance(outcome, herdr.PromptNotSubmitted)
                self.assertEqual(outcome.state, "not_sent")
                self.assertIn("embedded null byte", outcome.reason)
                self.assertFalse(script_prompts.typed_by_script("destination:p1", text))
                self.assertEqual(script_prompts.typed_by_script("sibling:p1", "/resume"), at_capacity)

    def test_declined_send_leaves_all_slash_records_at_capacity(self) -> None:
        from scripts.lib import conf, script_prompts

        with patch.object(conf.ConfigRead, "whole", return_value=1):
            script_prompts.record("sibling:p1", "/resume")
            with patch.object(herdr, "check_target", return_value=False):
                self.assertIsInstance(self.submit(timeout_ms=100, text="/resume"), herdr.PromptNotSubmitted)
        self.assertTrue(script_prompts.typed_by_script("sibling:p1", "/resume"))
        self.assertFalse(script_prompts.typed_by_script("destination:p1", "/resume"))

    def test_slash_record_checks_deadline_after_lock_acquisition(self) -> None:
        from scripts.lib import script_prompts

        locked = script_prompts.locked

        @contextmanager
        def slow_lock(deadline: float) -> Generator[None]:
            with locked(deadline):
                self.elapsed = deadline
                yield

        with (patch.object(script_prompts, "locked", side_effect=slow_lock),
              self.assertRaisesRegex(TimeoutError, "script prompt record deadline elapsed")):
            script_prompts.prepare_record("destination:p1", "/resume", deadline=0.05).publish()
        self.assertFalse(script_prompts.typed_by_script("destination:p1", "/resume"))

    def test_agent_not_ready_screen_read_uses_remaining_deadline(self) -> None:
        from scripts.lib import operation_deadline

        def start(*_args: object, program: str) -> None:
            del program
            self.elapsed = 0.99
            raise herdr_types.HerdrFailure("dialog", "agent_not_ready")

        def read(*_args: str) -> str:
            self.assertAlmostEqual(operation_deadline.remaining(), 0.01)
            return "Trust dialog"

        with (patch.object(self.client, "_start_claude", side_effect=start),
              patch.object(self.client, "run", side_effect=read) as diagnostic,
              redirect_stderr(io.StringIO()) as errors):
            outcome = self.client.start_agent("unit", "destination:p1", "claude", [], herdr.NoOpeningPrompt(), 1000)
        self.assertIsInstance(outcome, herdr.ClaudeStartupUnconfirmed)
        self.assertIn("Trust dialog", errors.getvalue())
        diagnostic.assert_called_once_with("pane", "read", "destination:p1", "--source", "visible")

    def test_matching_turn_during_first_target_retry_stops_submission(self) -> None:
        self.events.append((0.3, lambda: self.write_turn("resume the saved work")))
        with patch.object(herdr, "check_target", return_value=False):
            self.assertIsInstance(self.submit(timeout_ms=1000), herdr.PromptSubmitted)
        self.assertEqual((self.typed, self.enters), ([], []))
        self.assertLess(self.elapsed, 1)

    def test_both_opening_transports_use_the_remaining_launch_time(self) -> None:
        for send in ("typing", "enter"):
            with self.subTest(send=send):
                self.elapsed = 0
                self.typed.clear()
                self.enters.clear()
                self.screen = "────────\n❯ \n────────"
                self.submit_on_type = send == "typing"
                _ = self.path.write_bytes(b"")
                timeouts: list[float] = []
                timeout_ms = 1000 if send == "typing" else 5050

                def program(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
                    timeouts.append(timeout)
                    if send == "typing":
                        self.type_prompt(argv[-2], argv[-1])
                    else:
                        self.write_turn("resume the saved work")
                    return subprocess.CompletedProcess(argv, 0, "", "")

                def run(*arguments: str) -> str:
                    if arguments[:2] in (("agent", "prompt"), ("pane", "send-keys")):
                        return type(self.client).run(self.client, *arguments)
                    if send == "typing" and arguments[:2] == ("pane", "read"):
                        self.elapsed = 0.95
                    return self.read_screen(*arguments)

                transport, method = (("_prompt", type(self.client)._prompt) if send == "typing"  # pyright: ignore[reportPrivateUsage]
                                     else ("_send_keys", type(self.client)._send_keys))  # pyright: ignore[reportPrivateUsage]
                with (patch.object(self.client, transport, wraps=method.__get__(self.client)),
                      patch.object(self.client, "run", side_effect=run),
                      patch.object(pane_reader, "run_program", side_effect=program)):
                    self.assertIsInstance(self.submit(timeout_ms=timeout_ms), herdr.PromptSubmitted)
                self.assertEqual(len(timeouts), 1)
                self.assertAlmostEqual(timeouts[0], 0.05)

    def test_prompt_transport_wait_uses_the_time_left_after_process_start(self) -> None:
        from scripts.lib import operation_deadline

        for pause, started_at in ((0.0, 0.03), (0.03, 0.031)):
            with self.subTest(pause=pause):
                self.elapsed = 0.0
                timeouts: list[float] = []

                def monotonic() -> float:
                    now = self.elapsed
                    if now == 0.0:
                        self.elapsed = pause
                    return now

                def communicate(*, timeout: float) -> tuple[str, str]:
                    timeouts.append(timeout)
                    return "", ""

                process = mock.MagicMock(returncode=0, communicate=communicate)

                def spawn(*_args: object, **_kwargs: object) -> object:
                    self.elapsed = started_at
                    return process

                with (operation_deadline.within(0.05), patch.object(time, "monotonic", side_effect=monotonic),
                      patch.object(subprocess, "Popen", side_effect=spawn)):
                    _ = pane_reader.run_program(["herdr", "--session", "agents", "agent", "prompt", "w1:p1", "continue"])
                self.assertEqual(len(timeouts), 1)
                self.assertAlmostEqual(timeouts[0], 0.05 - started_at)

    def test_signal_and_close_refuse_an_opening_composer_option(self) -> None:
        check = cast(Callable[..., bool], herdr.check_target)
        composer = herdr._OpeningComposer.EMPTY  # pyright: ignore[reportPrivateUsage]
        for action in ("signal", "close"):
            with self.subTest(action=action):
                with self.assertRaises(TypeError):
                    _ = check(self.transcript.session_id, action=action, opening_composer=composer)

    def test_slash_command_recorded_as_command_tags_is_submitted_once(self) -> None:
        text = "/showrunner:produce /x/doc.md resume"
        recorded = ("<command-message>showrunner:produce</command-message>\n"
                    "<command-name>/showrunner:produce</command-name>\n"
                    "<command-args>/x/doc.md resume</command-args>")
        self.drop_all = True
        self.events.append((8, lambda: self.write_turn(recorded, seconds_after_launch=8)))
        outcome = self.submit(timeout_ms=30_000, text=text)
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual(cast(herdr.PromptSubmitted, outcome).at, self.launched_at + timedelta(seconds=8))
        self.assertEqual(self.typed, [("destination:p1", text, 0)])
        self.assertEqual(self.enters, [])

    def test_slash_command_recorded_as_raw_text_is_submitted_once(self) -> None:
        text = "/showrunner:produce /x/doc.md resume"
        self.drop_all = True
        self.events.append((8, lambda: self.write_turn(text, seconds_after_launch=8)))
        outcome = self.submit(timeout_ms=30_000, text=text)
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual(cast(herdr.PromptSubmitted, outcome).at, self.launched_at + timedelta(seconds=8))
        self.assertEqual(self.typed, [("destination:p1", text, 0)])
        self.assertEqual(self.enters, [])

    def test_real_recorded_showrunner_resume_row_is_submitted_once(self) -> None:
        self.launched_at = datetime.fromisoformat("2026-10-18T04:38:39+00:00")
        text = "/showrunner:produce /home/natepiano/rust/cargo-liner-style/docs/cargo-liner-style-production.md resume"
        row = {"type": "user", "timestamp": "2026-10-18T04:38:44.088Z", "message": {"role": "user", "content": "<command-message>showrunner:produce</command-message>\n<command-name>/showrunner:produce</command-name>\n<command-args>/home/natepiano/rust/cargo-liner-style/docs/cargo-liner-style-production.md resume</command-args>"}}
        self.drop_all = True
        def record_turn() -> None:
            _ = self.path.write_text(json.dumps(row) + "\n")
        self.events.append((5.088, record_turn))
        outcome = self.submit(timeout_ms=30_000, text=text)
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual(cast(herdr.PromptSubmitted, outcome).at,
                         datetime.fromisoformat("2026-10-18T04:38:44.088+00:00"))
        self.assertEqual(self.typed, [("destination:p1", text, 0)])
        self.assertEqual(self.enters, [])

    PRODUCE = "/showrunner:produce /x/doc.md resume"

    def write_rejection(self, command: str) -> None:
        """Claude's answer to a command its list lacks, as session cbc14765 recorded it on 2026-10-21."""
        at = (self.launched_at + timedelta(seconds=self.elapsed + 1)).isoformat()
        with self.path.open("a") as stream:
            for content in (f"Unknown command: {command}", "Args from unknown skill: /x/doc.md resume"):
                _ = stream.write(json.dumps({"type": "system", "subtype": "informational", "content": content,
                                             "isMeta": False, "level": "warning", "timestamp": at}) + "\n")

    def submit_command(self, accept: Callable[[str, int], bool], timeout_ms: int = 90_000) -> herdr.PromptSubmitOutcome:
        """Type into a session that answers `Unknown command` unless `accept(text, typing)` takes the text."""
        def type_text(pane: str, text: str) -> None:
            self.typed.append((pane, text, self.elapsed))
            if accept(text, len(self.typed)):
                self.write_turn(text, seconds_after_launch=self.elapsed + 1)
            else:
                self.write_rejection(text.split()[0])
        with patch.object(self.client, "_prompt", side_effect=type_text):
            return self.submit(timeout_ms, text=self.PRODUCE)

    def command_file(self) -> Path:
        path = self.transcript.config_dir / "commands/showrunner/produce.md"
        path.parent.mkdir(parents=True)
        _ = path.write_text("# Produce\n")
        return path

    def test_slash_command_matching_requires_the_name_arguments_and_non_meta_user(self) -> None:
        for text, content, kind, meta, matches in (
            ("/check", "<command-name>/check</command-name>", "user", False, True),
            ("/check   /x/doc.md resume  ", "<command-name>/check</command-name>\n<command-args>/x/doc.md resume</command-args>", "user", False, True),
            ("/check /x/doc.md", "<command-name>/other</command-name>\n<command-args>/x/doc.md</command-args>", "user", False, False),
            ("/check /x/doc.md", "<command-name>/check</command-name>\n<command-args>/x/other.md</command-args>", "user", False, False),
            ("/check /x/doc.md", "<command-name>/check</command-name>", "user", False, False),
            ("/check", "<command-name>/check</command-name>", "user", True, False),
            ("/check", "<command-name>/check</command-name>", "assistant", False, False),
        ):
            with self.subTest(text=text, content=content, kind=kind, meta=meta):
                _ = self.path.write_text("")
                self.write_turn(content, kind=kind, meta=meta)
                outcome = herdr.submitted_prompt(self.transcript, text, self.launched_at)
                self.assertEqual(isinstance(outcome, herdr.PromptSubmitted), matches)

    def test_final_read_finds_a_turn_after_the_last_deadline_poll(self) -> None:
        self.drop_all = True
        def screen_after_poll(*arguments: str) -> str:
            if self.elapsed >= 5:
                self.write_turn("resume the saved work", seconds_after_launch=5)
            return self.read_screen(*arguments)
        with patch.object(self.client, "run", side_effect=screen_after_poll):
            outcome = self.submit(timeout_ms=5_000)
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual(cast(herdr.PromptSubmitted, outcome).at, self.launched_at + timedelta(seconds=5))
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [])

    def test_final_read_also_precedes_a_non_deadline_give_up(self) -> None:
        self.drop_all = True
        def screen_after_poll(*arguments: str) -> str:
            if self.elapsed >= 5:
                self.write_turn("resume the saved work", seconds_after_launch=5)
                self.screen = "────────\n❯ another task\n────────"
            return self.read_screen(*arguments)
        with patch.object(self.client, "run", side_effect=screen_after_poll):
            outcome = self.submit()
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [])

    def test_final_read_finds_a_turn_when_the_screen_read_fails_after_the_last_poll(self) -> None:
        self.drop_all = True
        def screen_after_poll(*arguments: str) -> str:
            if self.elapsed >= 5:
                self.write_turn("resume the saved work", seconds_after_launch=5)
                raise OSError("scratch pane read failed")
            return self.read_screen(*arguments)
        with patch.object(self.client, "run", side_effect=screen_after_poll):
            outcome = self.submit()
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [])

    def test_lost_prompt_is_sent_once_even_after_loading_finishes(self) -> None:
        self.drop_before = 7
        self.submit_on_type = True
        outcome = self.submit(timeout_ms=90_000)
        self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
        self.assertEqual([(pane, text) for pane, text, _at in self.typed],
                         [("destination:p1", script_prompt("resume the saved work"))])
        self.assertEqual(self.typed[0][2], 0)
        self.assertEqual(self.elapsed, 90)
        self.assertEqual(self.enters, [])

    def test_unreadable_accepted_turn_blocks_retyping_until_the_deadline(self) -> None:
        self.turn_delay = 8
        with self.unreadable_transcript(8, 20) as failures:
            outcome = self.submit(timeout_ms=16_000)
        self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
        failure = cast(herdr.PromptNotSubmitted, outcome)
        self.assertIn("transcript unreadable", failure.reason)
        self.assertIn("prompt transport attempts: 1", failure.reason)
        self.assertEqual(failure.screen, self.screen)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [])
        self.assertEqual(self.elapsed, 16)
        self.assertTrue(any(at >= 10 for at in failures))
        self.assertIsInstance(herdr.submitted_prompt(self.transcript, "resume the saved work", self.launched_at),
                              herdr.PromptSubmitted)

        with self.subTest(transcript="malformed Codex line"):
            from scripts.agents.stop_resume import CodexProducerPromptCursor

            self.typed.clear()
            self.turn_delay = 0
            self.path = self.transcript.config_dir / "sessions" / f"rollout-{self.transcript.session_id}.jsonl"
            self.path.parent.mkdir()
            cursor = CodexProducerPromptCursor(self.transcript, self.launched_at)

            def type_with_malformed_record(pane: str, text: str) -> None:
                self.type_prompt(pane, text)
                _ = self.path.write_text('{"type":broken}\n')
                self.screen = "────────\n❯ \n────────"

            opening = herdr.OpeningPrompt("resume the saved work", self.transcript, cursor=cursor)
            with patch.object(self.client, "_prompt", side_effect=type_with_malformed_record):
                outcome = self.client.submit_opening_prompt("destination:p1", opening, self.launched_at, 16_000)
            self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
            self.assertEqual(len(self.typed), 1)
            self.assertEqual(self.enters, [])
            self.assertIsInstance(cursor.readability, herdr.TranscriptUnreadable)
            retry = herdr.OpeningPrompt(opening.text, self.transcript, cursor=cursor, resend_once=True)
            with patch.object(self.client, "_prompt", side_effect=type_with_malformed_record):
                outcome = self.client.submit_opening_prompt("destination:p1", retry, self.launched_at, 16_000)
            self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
            self.assertEqual(len(self.typed), 2)
            self.assertEqual(self.enters, [])
            self.write_turn(opening.text)
            self.assertIsInstance(cursor.submitted_prompt(script_prompt(opening.text)), herdr.PromptSubmitted)

    def test_unreadable_accepted_turn_is_found_after_reads_recover_without_retyping(self) -> None:
        self.turn_delay = 8
        with self.unreadable_transcript(8, 13) as failures:
            outcome = self.submit(timeout_ms=30_000)
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [])
        self.assertTrue(failures)
        self.assertGreaterEqual(self.elapsed, 13)
        self.assertLess(self.elapsed, 30)

    def test_transcript_becoming_unreadable_at_the_final_check_blocks_enter(self) -> None:
        self.write_turn("older context", kind="assistant", seconds_after_launch=-1)
        self.events.append((1, lambda: setattr(self, "working_until", 9)))

        original_open = Path.open
        failures: list[float] = []
        blocked = False

        def show_draft(*arguments: str) -> str:
            nonlocal blocked
            blocked = self.elapsed >= 10
            return self.read_screen(*arguments)

        @contextmanager
        def open_transcript(path: Path, mode: str = "r", buffering: int = -1, encoding: str | None = None,
                            errors: str | None = None, newline: str | None = None) -> Generator[BinaryIO | TextIO]:
            if path == self.path and mode == "rb" and blocked:
                failures.append(self.elapsed)
                raise PermissionError("scratch final transcript check unreadable")
            with original_open(path, mode, buffering, encoding, errors, newline) as stream:
                yield cast(BinaryIO | TextIO, stream)

        with (patch.object(self.client, "run", side_effect=show_draft),
              patch.object(Path, "open", open_transcript)):
            outcome = self.submit(timeout_ms=16_000)
        self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
        self.assertIn("transcript unreadable", cast(herdr.PromptNotSubmitted, outcome).reason)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [])
        self.assertTrue(failures)
        self.assertEqual(failures[0], 10)
        self.assertEqual(self.elapsed, 16)

    def test_missing_composer_during_loading_recovers_without_retyping_the_lost_prompt(self) -> None:
        self.drop_before = 7
        self.submit_on_type = True
        self.events.append((1, lambda: setattr(self, "screen", "Restoring conversation")))
        self.events.append((7, lambda: setattr(self, "screen", "────────\n❯ \n────────")))
        outcome = self.submit(timeout_ms=90_000)
        self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.typed[0][2], 0)
        self.assertEqual(self.elapsed, 90)
        self.assertEqual(self.enters, [])

    def test_turn_after_the_previous_settle_interval_confirms_one_typing(self) -> None:
        self.turn_delay = 12
        self.assertIsInstance(self.submit(timeout_ms=16_000), herdr.PromptSubmitted)
        self.assertGreaterEqual(self.elapsed, 12)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [])

    def test_accepted_prompt_with_a_turn_eight_seconds_late_is_never_typed_again(self) -> None:
        self.turn_delay = 8
        cursors: list[herdr.TranscriptCursor] = []
        original_read = herdr.TranscriptCursor.read_turns

        def read_turns(cursor: herdr.TranscriptCursor) -> list[tuple[datetime, dict[str, object]]]:
            cursors.append(cursor)
            return original_read(cursor)

        with patch.object(herdr.TranscriptCursor, "read_turns", autospec=True, side_effect=read_turns):
            outcome = self.submit(timeout_ms=90_000)
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertGreaterEqual(self.elapsed, 8)
        self.assertEqual(self.enters, [])
        self.assertGreater(len(cursors), 2)
        self.assertTrue(all(cursor is cursors[0] for cursor in cursors))

    def test_accepted_enter_with_a_turn_eight_seconds_late_is_not_retyped(self) -> None:
        def queued_enter(pane: str, *keys: str) -> None:
            self.enters.append((pane, keys))
            self.screen = "────────\n❯ \n────────"
            self.events.append((self.elapsed + 8,
                lambda: self.write_turn("resume the saved work", seconds_after_launch=self.elapsed + 1)))

        with patch.object(self.client, "_send_keys", side_effect=queued_enter):
            self.assertIsInstance(self.submit(), herdr.PromptSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [("destination:p1", ("Enter",))])
        self.assertGreaterEqual(self.elapsed, 13)

    def test_working_session_with_a_queued_prompt_waits_for_its_twenty_second_turn(self) -> None:
        self.turn_delay = 20
        self.events.append((1, lambda: setattr(self, "working_until", 25)))
        outcome = self.submit(timeout_ms=90_000)
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertGreaterEqual(self.elapsed, 20)
        self.assertEqual(self.enters, [])

    def test_agent_busy_at_launch_receives_no_input_until_idle(self) -> None:
        self.working_until = 3
        self.submit_on_type = True

        def still_busy() -> None:
            self.assertEqual((self.typed, self.enters), ([], []))

        self.events.append((2, still_busy))
        self.assertIsInstance(self.submit(timeout_ms=6000), herdr.PromptSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertGreaterEqual(self.typed[0][2], 3)
        self.assertEqual(self.enters, [])

    def test_visible_empty_composer_is_required_even_when_herdr_reports_ready(self) -> None:
        self.screen = "Loading the saved conversation"
        self.events.append((4, lambda: setattr(self, "screen", "────────\n❯ \n────────")))
        self.submit_on_type = True
        outcome = self.submit()
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertGreaterEqual(self.typed[0][2], 4)

    def test_other_text_in_the_composer_is_never_overwritten(self) -> None:
        self.screen = "────────\n❯ the user is editing this\n────────"
        with patch.object(self.client, "_send_keys") as keys:
            self.assertIsInstance(self.submit(timeout_ms=1_000), herdr.PromptNotSubmitted)
        keys.assert_not_called()
        self.assertEqual(self.elapsed, 1)
        self.assertEqual((self.typed, self.enters), ([], []))
        self.assertEqual(self.screen, "────────\n❯ the user is editing this\n────────")

    def test_other_text_appearing_after_a_lost_prompt_blocks_retyping(self) -> None:
        self.drop_all = True
        self.events.append((3, lambda: setattr(self, "screen", "────────\n❯ another task\n────────")))
        outcome = self.submit(timeout_ms=30_000)
        self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [])

    def test_changed_recipient_blocks_enter_on_the_draft(self) -> None:
        self.events.append((1, lambda: setattr(self, "working_until", 7)))
        original = herdr.PromptRecipientProcess(23456, "first-recipient")
        replacement = herdr.PromptRecipientProcess(34567, "replacement-process")
        def observe_recipient(_session: str) -> herdr.PromptRecipientProcess:
            return original if self.elapsed < 6 else replacement

        with patch.object(herdr, "prompt_recipient_process", side_effect=observe_recipient):
            outcome = self.submit(timeout_ms=90_000)
        self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
        self.assertIn("recipient changed", cast(herdr.PromptNotSubmitted, outcome).reason)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [])

    def test_idle_pane_without_interactive_ready_or_remote_control_receives_prompt(self) -> None:
        self.submit_on_type = True
        _ = self.path.write_text("")
        result = self.client.result

        def observe(*arguments: str) -> dict[str, object]:
            if arguments == ("agent", "get", "destination:p1"):
                return {"agent": {"agent_status": "idle"}}
            return result(*arguments)

        def readiness(pane: str) -> herdr.WorkerReadiness:
            return type(self.client).readiness(self.client, pane)

        with (patch.object(self.client, "result", side_effect=observe),
              patch.object(self.client, "readiness", side_effect=readiness)):
            self.assertIsInstance(self.submit(), herdr.PromptSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [])

    def test_ready_session_still_requires_a_visible_empty_composer(self) -> None:
        self.screen = "Restoring conversation"
        self.events.append((2, lambda: setattr(self, "screen", "────────\n❯ \n────────")))
        self.submit_on_type = True
        self.assertIsInstance(self.submit(), herdr.PromptSubmitted)
        self.assertGreaterEqual(self.typed[0][2], 2)

    def test_idle_pane_waits_for_a_visible_empty_composer(self) -> None:
        self.screen = "Restoring conversation"
        self.events.append((2, lambda: setattr(self, "screen", "────────\n❯ \n────────")))
        self.submit_on_type = True
        self.assertIsInstance(self.submit(), herdr.PromptSubmitted)
        self.assertGreaterEqual(self.typed[0][2], 2)

    def test_late_turn_during_a_blocked_enter_gate_confirms_submission(self) -> None:
        self.events.append((1, lambda: setattr(self, "working_until", 11)))
        recipient = herdr.PromptRecipientProcess(23456, "same-recipient")

        def observe_recipient(_session: str) -> herdr.PromptRecipientProcess:
            if self.elapsed >= 10:
                self.write_turn("resume the saved work", seconds_after_launch=self.elapsed + 1)
            return recipient

        with patch.object(herdr, "prompt_recipient_process", side_effect=observe_recipient):
            self.assertIsInstance(self.submit(), herdr.PromptSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [])

    def test_failure_carries_the_last_screen_without_ansi_and_only_its_last_forty_lines(self) -> None:
        self.drop_all = True
        failed_screen = "\n".join(f"\x1b[31mloading row {index}\x1b[0m" for index in range(45))
        self.events.append((1, lambda: setattr(self, "screen", failed_screen)))
        outcome = self.submit()
        self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
        failure = cast(herdr.PromptNotSubmitted, outcome)
        self.assertEqual(failure.screen, "\n".join(f"loading row {index}" for index in range(5, 45)))
        self.assertIn("1", failure.reason)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(herdr.decode_prompt_outcome(herdr.encode_prompt_outcome(failure)), failure)

    def test_not_submitted_screen_round_trips_and_old_records_keep_the_not_read_state(self) -> None:
        failure = herdr.PromptNotSubmitted("lost after one typing", "────────\n❯ \n────────")
        encoded = herdr.encode_prompt_outcome(failure)
        self.assertEqual(json.loads(encoded), {"kind": "not submitted", "reason": failure.reason,
                                               "screen": failure.screen})
        self.assertEqual(herdr.decode_prompt_outcome(encoded), failure)
        legacy = herdr.PromptNotSubmitted("old failure")
        self.assertIsInstance(legacy.screen, herdr.PromptScreenNotRead)
        self.assertNotIn("screen", cast(dict[str, object], json.loads(herdr.encode_prompt_outcome(legacy))))
        self.assertEqual(herdr.decode_prompt_outcome('{"kind":"not submitted","reason":"old failure"}'), legacy)
        self.assertEqual(herdr.decode_prompt_outcome(herdr.encode_prompt_outcome(
            herdr.PromptNotSubmitted("empty visible screen", ""))),
            herdr.PromptNotSubmitted("empty visible screen", ""))

    def test_prelaunch_cursor_skips_complete_history_without_parsing_json(self) -> None:
        self.write_turn("old context", kind="assistant", seconds_after_launch=-1)
        cursor = herdr.TranscriptCursor(self.transcript, self.launched_at)
        with patch.object(json, "loads", side_effect=AssertionError("historical JSON read")):
            cursor.skip_existing_turns()
        self.assertEqual(cursor.offsets[self.path], self.path.stat().st_size)
        self.assertEqual(cursor.read_turns(), [])
        self.write_turn("resume the saved work")
        self.assertIsInstance(cursor.submitted_prompt("resume the saved work"), herdr.PromptSubmitted)

    def test_prelaunch_cursor_keeps_an_incomplete_final_row(self) -> None:
        text = "resume the saved work – saved context"
        row = (json.dumps({
            "type": "user",
            "timestamp": (self.launched_at + timedelta(seconds=1)).isoformat(),
            "message": {"role": "user", "content": script_prompt(text)},
        }, ensure_ascii=False) + "\n").encode()
        split = row.index("–".encode()) + 1
        _ = self.path.write_bytes(row[:split])
        cursor = herdr.TranscriptCursor(self.transcript, self.launched_at)
        cursor.skip_existing_turns()
        self.assertEqual(cursor.offsets[self.path], 0)
        with self.path.open("ab") as stream:
            _ = stream.write(row[split:])
        self.assertIsInstance(cursor.submitted_prompt(text), herdr.PromptSubmitted)

    def test_prompt_submission_keeps_the_prelaunch_cursor(self) -> None:
        self.write_turn("old context", kind="assistant", seconds_after_launch=-1)
        cursor = herdr.TranscriptCursor(self.transcript, self.launched_at)
        cursor.skip_existing_turns()
        before = cursor.offsets[self.path]
        self.submit_on_type = True
        result = self.client.submit_opening_prompt(
            "destination:p1", herdr.OpeningPrompt("resume the saved work", self.transcript, cursor=cursor),
            self.launched_at, 1000,
        )
        self.assertIsInstance(result, herdr.PromptSubmitted)
        self.assertGreater(cursor.offsets[self.path], before)

    def check_start_cursor(self, *, supplied: bool, native_identity_changes: bool) -> None:
        self.write_turn("prelaunch-only-history", kind="assistant", seconds_after_launch=-1)
        historical_size = self.path.stat().st_size
        requested = (herdr.SessionTranscript(self.transcript.config_dir, "before-native")
                     if native_identity_changes else self.transcript)
        source = self.path.with_name(requested.session_id + ".jsonl")
        if source != self.path:
            _ = source.write_bytes(self.path.read_bytes())
        cursor: herdr.TranscriptCursor | herdr.UnspecifiedPromptTranscript = herdr.UnspecifiedPromptTranscript()
        if supplied:
            cursor = herdr.TranscriptCursor(requested, self.launched_at)
            cursor.skip_existing_turns()
        publications: list[herdr.SessionTranscript] = []
        seen: list[herdr.TranscriptCursor] = []
        positions: list[dict[Path, int]] = []
        original_read = herdr.TranscriptCursor.read_turns

        def read_turns(reader: herdr.TranscriptCursor) -> list[tuple[datetime, dict[str, object]]]:
            seen.append(reader)
            positions.append(dict(reader.offsets))
            return original_read(reader)

        def start(*_args: object, **_kwargs: object) -> None:
            self.write_turn("resume the saved work")
            self.write_turn("Resumed work", kind="assistant", seconds_after_launch=2)

        def publish(actual: herdr.SessionTranscript) -> None:
            publications.append(actual)

        cast(Mock, self.start).side_effect = start
        with (patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(
                  pane_reader.PaneSessionReport(self.transcript.session_id), "fixture-prompt-recipient", {})),
              patch.object(self.client, "native_session", return_value=self.transcript.session_id),
              patch.object(herdr.TranscriptCursor, "read_turns", read_turns),
              patch.object(json, "loads", wraps=json.loads) as parsed):
            outcome = self.client.start_agent("moved-session", "destination:p1", "claude",
                ["--resume", requested.session_id],
                herdr.OpeningPrompt("resume the saved work", requested, publish, cursor), 1000)
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        cast(Mock, self.start).assert_called_once()
        self.assertEqual(self.typed, [])
        self.assertEqual(self.enters, [])
        self.assertEqual(publications, [self.transcript])
        self.assertTrue(seen)
        self.assertTrue(all(reader is seen[0] for reader in seen))
        if supplied and native_identity_changes:
            assert isinstance(cursor, herdr.TranscriptCursor)
            self.assertIsNot(seen[0], cursor)
            self.assertEqual(cursor.transcript, requested)
            self.assertEqual(cursor.offsets, {source: historical_size})
        elif supplied:
            self.assertIs(seen[0], cursor)
        self.assertEqual(seen[0].transcript, self.transcript)
        self.assertEqual(positions[0], {} if native_identity_changes else {self.path: historical_size})
        self.assertEqual(len(seen[0].read_turns()), 2)
        self.assertEqual(any("prelaunch-only-history" in str(value)
                            for parsed_call in parsed.call_args_list
                            for value in cast(tuple[object, ...], parsed_call.args)), native_identity_changes)

    def test_start_positions_an_automatic_cursor_before_the_agent_command(self) -> None:
        self.check_start_cursor(supplied=False, native_identity_changes=False)

    def test_start_keeps_a_supplied_cursor_and_its_publication_callback(self) -> None:
        self.check_start_cursor(supplied=True, native_identity_changes=False)

    def test_start_moves_a_supplied_cursor_to_the_native_transcript(self) -> None:
        self.check_start_cursor(supplied=True, native_identity_changes=True)

    def test_start_moves_an_automatic_cursor_to_the_native_transcript(self) -> None:
        self.check_start_cursor(supplied=False, native_identity_changes=True)

    def test_transcript_cursor_reads_only_appended_bytes_after_its_first_poll(self) -> None:
        self.write_turn("old context " * 1000, kind="assistant", seconds_after_launch=-1)
        first_size = self.path.stat().st_size
        cursor = herdr.TranscriptCursor(self.transcript, self.launched_at)
        positions: list[int] = []
        original_open = Path.open

        @contextmanager
        def traced_open(path: Path, mode: str) -> Generator[BinaryIO]:
            self.assertEqual(mode, "rb")
            with original_open(path, mode) as raw:
                stream = cast(BinaryIO, raw)
                tracked = Mock(wraps=stream)

                def readline() -> bytes:
                    positions.append(stream.tell())
                    return stream.readline()

                cast(Mock, tracked.readline).side_effect = readline
                yield cast(BinaryIO, tracked)

        with patch.object(Path, "open", traced_open):
            self.assertIsInstance(cursor.submitted_prompt("resume the saved work"), herdr.PromptNotSubmitted)
        self.assertEqual(positions[0], 0)
        self.write_turn("resume the saved work")
        positions.clear()
        with patch.object(Path, "open", traced_open):
            self.assertIsInstance(cursor.submitted_prompt("resume the saved work"), herdr.PromptSubmitted)
        self.assertEqual(positions[0], first_size)
        self.assertTrue(all(position >= first_size for position in positions))
        positions.clear()
        with patch.object(Path, "open", traced_open):
            self.assertIsInstance(cursor.submitted_prompt("resume the saved work"), herdr.PromptSubmitted)
        self.assertEqual(positions, [self.path.stat().st_size])

    def test_transcript_readability_requires_every_matching_file_and_recovers(self) -> None:
        cursor = herdr.TranscriptCursor(self.transcript, self.launched_at)
        self.assertEqual(cursor.read_turns(), [])
        self.assertIsInstance(cursor.readability, herdr.TranscriptReadable)
        self.write_turn("older context", kind="assistant", seconds_after_launch=-1)
        second = self.transcript.config_dir / "projects/other/moved-session.jsonl"
        second.parent.mkdir()
        _ = second.write_bytes(b"{}\n")
        with self.unreadable_transcript(0, 1) as failures:
            self.assertEqual(cursor.read_turns(), [])
            self.assertIsInstance(cursor.readability, herdr.TranscriptUnreadable)
        self.assertTrue(failures)
        self.assertIn(second, cursor.offsets)
        self.assertEqual(cursor.read_turns(), [])
        self.assertIsInstance(cursor.readability, herdr.TranscriptReadable)

    def test_transcript_cursor_waits_for_a_newline_and_a_complete_utf8_row(self) -> None:
        self.write_turn("resume the saved work – saved context")
        row = (json.dumps(json.loads(self.path.read_bytes()), ensure_ascii=False) + "\n").encode()
        split = row.index("–".encode()) + 1
        _ = self.path.write_bytes(row[:split])
        cursor = herdr.TranscriptCursor(self.transcript, self.launched_at)
        self.assertIsInstance(cursor.submitted_prompt("resume the saved work"), herdr.PromptNotSubmitted)
        with self.path.open("ab") as stream:
            _ = stream.write(row[split:-1])
        self.assertIsInstance(cursor.submitted_prompt("resume the saved work"), herdr.PromptNotSubmitted)
        with self.path.open("ab") as stream:
            _ = stream.write(b"\n")
        self.assertIsInstance(cursor.submitted_prompt("resume the saved work"), herdr.PromptSubmitted)
        self.assertEqual(len(cursor.read_turns()), 1)

    def test_transcript_cursor_restarts_after_shrink_and_keeps_offsets_per_project(self) -> None:
        self.write_turn("historical context " * 100, kind="assistant", seconds_after_launch=-1)
        cursor = herdr.TranscriptCursor(self.transcript, self.launched_at)
        self.assertIsInstance(cursor.submitted_prompt("resume the saved work"), herdr.PromptNotSubmitted)
        _ = self.path.write_bytes(b"")
        self.write_turn("resume the saved work")
        self.assertIsInstance(cursor.submitted_prompt("resume the saved work"), herdr.PromptSubmitted)
        # A replacement file cannot retain submit proof from rows it no longer contains.
        _ = self.path.write_bytes(b"{}\n")
        self.assertIsInstance(cursor.submitted_prompt("resume the saved work"), herdr.PromptNotSubmitted)
        second = self.transcript.config_dir / "projects/other/moved-session.jsonl"
        second.parent.mkdir()
        self.write_turn("resume the saved work")
        _ = second.write_bytes(self.path.read_bytes())
        _ = self.path.write_bytes(b"{}\n")
        self.assertIsInstance(cursor.submitted_prompt("resume the saved work"), herdr.PromptSubmitted)

    def test_empty_and_quoted_composers_share_the_readiness_parser(self) -> None:
        cases = (
            ("─── named composer ─\n❯ \xa0\n────────\n  footer", True, False),
            ("─── named composer ─\n❯ resume the saved work\n  ---\n  > quoted line\n────────\n  footer", False, True),
            ("────────\n  > resume the saved work\n────────", False, False),
            ("────────\n❯ resume the saved work\n────────\nAssistant output", False, False),
            # A new session's faint hint is not input, but coloured or bold typed text is.
            ("────────\r\n❯\xa0\x1b[0m\x1b[2mTry \"fix lint errors\"\x1b[0m\r\n────────\r\n  footer", True, False),
            ("────────\n❯ \x1b[38;2;200;100;50mresume the saved work\x1b[0m\n────────", False, True),
            ("────────\n❯ \x1b[1;2mhint\x1b[22mresume the saved work\x1b[0m\n────────", False, True))
        for screen, empty, contains in cases:
            with self.subTest(screen=screen):
                self.screen = screen
                composer = self.client.composer("destination:p1")
                self.assertEqual(isinstance(composer, herdr.ComposerInput) and not composer.text.strip(), empty)
                self.assertEqual(isinstance(composer, herdr.ComposerInput) and composer.contains("resume the saved work"), contains)
                state = self.client.prompt_input_state("destination:p1")
                self.assertEqual(isinstance(state, herdr.PromptInputReady), empty)

    def test_prompt_is_typed_only_after_the_destination_becomes_ready_ten_seconds_later(self) -> None:
        self.ready_at = 10
        self.submit_on_type = True
        self.assertIsInstance(self.submit(), herdr.PromptSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertGreaterEqual(self.typed[0][2], 10)
        self.assertEqual(self.enters, [])

    def test_meta_peer_turn_and_old_user_turn_cannot_prove_the_opening_prompt(self) -> None:
        self.write_turn("resume the saved work", meta=True)
        self.write_turn("resume the saved work", seconds_after_launch=-1)
        self.write_turn("resume the saved work", kind="assistant")
        self.write_turn("another task")
        self.drop_all = True
        self.assertIsInstance(self.submit(), herdr.PromptNotSubmitted)
        self.assertEqual(self.enters, [])

    def test_only_a_matching_new_user_turn_in_the_destination_transcript_proves_submit(self) -> None:
        sibling = self.path.with_name("sibling.jsonl")
        self.write_turn("resume the saved work", blocks=True)
        _ = self.path.rename(sibling)
        self.assertIsInstance(herdr.submitted_prompt(self.transcript, "resume the saved work", self.launched_at),
                              herdr.PromptNotSubmitted)
        self.write_turn("context before\nresume the saved work\ncontext after", blocks=True)
        proof = herdr.submitted_prompt(self.transcript, "resume the saved work", self.launched_at)
        self.assertEqual(proof, herdr.PromptSubmitted(self.launched_at + timedelta(seconds=1)))

    def test_a_ready_sibling_tab_never_makes_the_destination_ready(self) -> None:
        self.ready_at = 60
        outcome = self.submit(timeout_ms=1_000)
        self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
        self.assertEqual(set(self.ready_panes), {"destination:p1"})
        self.assertEqual((self.typed, self.enters), ([], []))
        self.assertLessEqual(self.elapsed, 1)

    def test_prompt_only_in_scrollback_is_never_flushed_with_enter(self) -> None:
        self.drop_all = True
        self.screen = "❯ resume the saved work\nPrevious response\n────────\n❯ \n────────"
        self.assertIsInstance(self.submit(), herdr.PromptNotSubmitted)
        self.assertTrue(1 <= len(self.typed) <= 3)
        self.assertEqual(self.enters, [])

    def test_an_old_bordered_prompt_above_a_new_unbordered_input_is_scrollback(self) -> None:
        self.screen = "────────\n❯ resume the saved work\n────────\nPrevious response\n❯ "
        self.assertIsInstance(self.submit(), herdr.PromptNotSubmitted)
        self.assertEqual(self.typed, [])
        self.assertEqual(self.enters, [])

    def test_old_bordered_prompt_above_assistant_output_without_a_new_marker_gets_no_enter(self) -> None:
        self.screen = "────────\n❯ resume the saved work\n────────\nAssistant response is streaming"
        self.assertIsInstance(self.submit(), herdr.PromptNotSubmitted)
        self.assertEqual(self.typed, [])
        self.assertEqual(self.enters, [])

    def test_assistant_output_with_a_footer_prefix_does_not_make_scrollback_live_input(self) -> None:
        self.screen = ("────────\n❯ resume the saved work\n────────\n"
                       "ctrl+c cancels the operation described above")
        composer = self.client.composer("destination:p1")
        self.assertFalse(isinstance(composer, herdr.ComposerInput) and composer.contains("resume the saved work"))
        self.assertIsInstance(self.submit(), herdr.PromptNotSubmitted)
        self.assertEqual(self.typed, [])
        self.assertEqual(self.enters, [])

    def test_bottom_composer_with_complete_footer_rows_still_gets_its_enter_retry(self) -> None:
        self.typed_screen = ("Assistant response above the composer\n────────\n❯ " + script_prompt("resume the saved work") + "\n────────\n"
                       + "  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"
                       + "  ? for shortcuts · ctrl+c to interrupt\n")
        self.submit_on_enter = 1
        self.assertIsInstance(self.submit(), herdr.PromptSubmitted)
        self.assertEqual(self.enters, [("destination:p1", ("Enter",))])

    def test_prompt_wrapped_inside_a_word_gets_one_enter_then_submission(self) -> None:
        self.typed_screen = '────────\n❯ <system-reminder source="script"> resume the sav\ned work </system-reminder>\n────────'
        self.submit_on_enter = 1
        self.assertIsInstance(self.submit(), herdr.PromptSubmitted)
        self.assertEqual([(pane, text) for pane, text, _at in self.typed],
                         [("destination:p1", script_prompt("resume the saved work"))])
        self.assertEqual(self.enters, [("destination:p1", ("Enter",))])

    @staticmethod
    def real_composer_screen(top_rule: str, *, marker_gap: str = " ", status_suffix: str = "",
                             mode: str = "⏵⏵ auto mode on · 1 shell",
                             input_text: str = "resume the saved work") -> str:
        input_text = script_prompt(input_text)
        # The test uses a generated composer and reads no live pane.
        return ("● Finished the previous task\n"
                "✻ Worked for 2m 10s\n"
                f"{top_rule}\n"
                f"❯{marker_gap}{input_text}\n"
                "────────────────────────────────────────────────────────────────\n"
                "  unit director for natedev | claude2 | claude-build-followups-two-accounts | "
                f"128,047 | Opus 5.5 high{status_suffix}\n"
                "  5-hour 100% left until 00:59 EDT | weekly 40% left until Thu 06:59 EDT\n"
                f"  {mode}\n"
                "\n"
                "  ● main\n"
                "  ◯ general-purpose  Check the regression   2m 10s · ↓ 127.6k tokens\n")

    def assert_real_composer_retries_once(self, text: str = "resume the saved work") -> None:
        self.submit_on_enter = 1
        outcome = self.submit(text=text)
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual([(pane, text) for pane, text, _at in self.typed],
                         [("destination:p1", script_prompt(text))])
        self.assertEqual(self.enters, [("destination:p1", ("Enter",))])
        self.assertGreaterEqual(cast(Mock, self.read).call_count, 2)

    def test_named_composer_with_status_mode_and_agent_footer_gets_one_enter_retry(self) -> None:
        self.typed_screen = self.real_composer_screen("──────────────────────── two-accounts ─")
        self.assert_real_composer_retries_once()

    def test_unnamed_composer_with_status_and_auto_cycle_footer_gets_one_enter_retry(self) -> None:
        self.typed_screen = self.real_composer_screen("────────────────────────────────────────",
                                               mode="⏵⏵ auto mode on (shift+tab to cycle)")
        self.assert_real_composer_retries_once()

    def test_named_composer_with_remote_control_status_suffix_gets_one_enter_retry(self) -> None:
        self.typed_screen = self.real_composer_screen("──────────────────────── style ─", status_suffix="        /rc")
        self.assert_real_composer_retries_once()

    def test_named_composer_with_no_break_space_after_marker_gets_one_enter_retry(self) -> None:
        self.typed_screen = self.real_composer_screen("──────────────────────── ups ─", marker_gap="\xa0")
        self.assert_real_composer_retries_once()

    def test_multiline_prompt_with_rule_like_rows_gets_one_enter_retry(self) -> None:
        prompt = script_prompt("resume the saved work\n--- context ---\n──── saved context ─\ncontinue here")
        self.typed_screen = self.real_composer_screen("──────────────────────── two-accounts ─", input_text=prompt)
        self.assert_real_composer_retries_once(prompt)

    def test_indented_quote_after_rule_inside_live_prompt_gets_one_enter_retry(self) -> None:
        prompt = script_prompt("resume the saved work\n---\n> quoted line\ncontinue here")
        visible_input = "resume the saved work\n  ---\n  > quoted line\n  continue here"
        self.typed_screen = self.real_composer_screen("──────────────────────── two-accounts ─",
                                               input_text=visible_input)
        self.assert_real_composer_retries_once(prompt)

    def test_old_quoted_prompt_above_empty_live_composer_gets_no_enter(self) -> None:
        prompt = script_prompt("resume the saved work\n---\n> quoted line\ncontinue here")
        old_input = "resume the saved work\n  ---\n  > quoted line\n  continue here"
        self.drop_all = True
        self.screen = ("─── old session ─\n❯ " + old_input + "\n────────\n● Finished that task\n"
                       + self.real_composer_screen("──────────────────────── two-accounts ─", input_text=""))
        self.assertIsInstance(self.submit(text=prompt), herdr.PromptNotSubmitted)
        self.assertTrue(self.typed)
        self.assertTrue(all((pane, text) == ("destination:p1", script_prompt(prompt)) for pane, text, _at in self.typed))
        self.assertEqual(self.enters, [])

    def test_named_composer_with_rule_character_in_label_gets_one_enter_retry(self) -> None:
        self.typed_screen = self.real_composer_screen("─── two─accounts ─")
        self.assert_real_composer_retries_once()

    def test_old_rule_containing_prompt_above_empty_live_composer_gets_no_enter(self) -> None:
        prompt = script_prompt("resume the saved work\n--- context ---\n──── saved context ─\ncontinue here")
        self.drop_all = True
        self.screen = ("─── old session ─\n❯ " + prompt + "\n────────\n● Finished that task\n"
                       + self.real_composer_screen("──────────────────────── two-accounts ─", input_text=""))
        self.assertIsInstance(self.submit(text=prompt), herdr.PromptNotSubmitted)
        self.assertTrue(self.typed)
        self.assertTrue(all((pane, text) == ("destination:p1", script_prompt(prompt)) for pane, text, _at in self.typed))
        self.assertEqual(self.enters, [])

    def test_named_composer_does_not_retry_prompt_visible_only_above_its_empty_input(self) -> None:
        self.drop_all = True
        self.screen = ("❯ resume the saved work\n"
                       + self.real_composer_screen("──────────────────────── two-accounts ─", input_text=""))
        self.assertIsInstance(self.submit(), herdr.PromptNotSubmitted)
        self.assertTrue(1 <= len(self.typed) <= 3)
        self.assertEqual(self.enters, [])

    def test_named_bordered_prompt_above_column_zero_output_gets_no_enter(self) -> None:
        self.screen = (self.real_composer_screen("──────────────────────── two-accounts ─")
                       + "ctrl+c cancels the operation described above\n")
        self.assertIsInstance(self.submit(), herdr.PromptNotSubmitted)
        self.assertEqual(self.typed, [])
        self.assertEqual(self.enters, [])

    def test_real_composer_retry_still_rechecks_its_recipient_before_enter(self) -> None:
        self.typed_screen = self.real_composer_screen("──────────────────────── two-accounts ─")

        def recipient(_session: str) -> herdr.PromptRecipientProcess:
            return (herdr.PromptRecipientProcess(34567, "replacement-process") if self.typed
                    else herdr.PromptRecipientProcess(23456, "first-recipient"))

        with patch.object(herdr, "prompt_recipient_process", side_effect=recipient):
            outcome = self.submit()
        self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
        self.assertIn("recipient changed", cast(herdr.PromptNotSubmitted, outcome).reason)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [])


    def test_done_recipient_does_not_retype_a_lost_prompt(self) -> None:
        self.drop_before = 7
        self.submit_on_type = True
        with patch.object(self.client, "readiness", return_value={"agent_status": herdr.AgentStatus.DONE, "interactive_ready": True}):
            outcome = self.submit()
        self.assertIn("sent once, not confirmed", cast(herdr.PromptNotSubmitted, outcome).reason)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.elapsed, 30)

    def test_remote_control_turn_does_not_make_a_loading_destination_ready(self) -> None:
        self.ready_at = 60
        self.write_turn("/remote-control is active", kind="system")
        self.submit_on_type = True
        self.assertIsInstance(self.submit(timeout_ms=1_000), herdr.PromptNotSubmitted)
        self.assertEqual((self.typed, self.enters), ([], []))

    def test_promptless_codex_restart_needs_no_transcript_or_submit(self) -> None:
        with (codex_launch_evidence(self.root, ["codex"]) as process_info,
              patch.object(self.client, "result", return_value=process_info)):
            outcome = self.client.start_agent("codex-worker", "destination:p1", "codex", [],
                                              herdr.NoOpeningPrompt(), 1_000)
        self.assertIsInstance(outcome, herdr.PromptSubmissionNotRequired)
        self.assertEqual((self.typed, self.enters, self.ready_panes), ([], [], []))

    def test_no_user_turn_and_no_prompt_in_the_input_reports_not_submitted(self) -> None:
        self.drop_all = True
        outcome = self.submit(timeout_ms=90_000)
        self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [])
        self.assertLessEqual(self.elapsed, 90)
        self.assertTrue(all(at < 90 for _pane, _text, at in self.typed))
        self.assertEqual(self.elapsed, 90)
        self.assertIn("sent once, not confirmed", cast(herdr.PromptNotSubmitted, outcome).reason)
        self.assertIn("prompt transport attempts: 1", cast(herdr.PromptNotSubmitted, outcome).reason)
        self.assertEqual(cast(herdr.PromptNotSubmitted, outcome).screen, self.screen)


    def test_an_unknown_command_is_not_typed_again_after_its_list_settles(self) -> None:
        outcome = self.submit_command(lambda _text, typing: typing == 2)
        self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
        self.assertEqual([text for _pane, text, _at in self.typed], [self.PRODUCE])
        self.assertIn("Unknown command", cast(herdr.PromptNotSubmitted, outcome).reason)
        self.assertEqual(self.enters, [])


    def test_an_unknown_command_with_no_file_reports_the_refusal(self) -> None:
        outcome = self.submit_command(lambda _text, _typing: False)
        self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
        reason = cast(herdr.PromptNotSubmitted, outcome).reason
        self.assertIn("Claude answered Unknown command: /showrunner:produce; prompt transport attempts: 1", reason)
        self.assertEqual([text for _pane, text, _at in self.typed], [self.PRODUCE])
        self.assertEqual(cast(herdr.PromptNotSubmitted, outcome).state, "unknown")


    def test_rejections_count_only_this_prompts_command(self) -> None:
        cursor = herdr.TranscriptCursor(self.transcript, self.launched_at)
        for command in ("/showrunner:produce-x", "/showrunner:producer", "/showrunner:produce", "/compat. Did you mean /compact?"):
            self.write_rejection(command)
        self.assertEqual(cursor.command_rejections(self.PRODUCE), 1)
        self.assertEqual(cursor.command_rejections("resume the saved work"), 0)


    def test_missing_composer_waits_for_the_deadline_and_carries_the_last_screen(self) -> None:
        self.drop_all = True
        self.events.append((1, lambda: setattr(self, "screen", "Restoring conversation")))
        self.events.append((11, lambda: setattr(self, "screen", "Still loading conversation")))
        outcome = self.submit(timeout_ms=16_000)
        self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
        failure = cast(herdr.PromptNotSubmitted, outcome)
        self.assertIn("deadline", failure.reason)
        self.assertEqual(failure.screen, "Still loading conversation")
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [])
        self.assertEqual(self.elapsed, 16)


    def test_lost_prompt_is_not_retyped_after_a_deadline_inside_the_settle_window(self) -> None:
        self.drop_all = True
        outcome = self.submit(timeout_ms=9_000)
        self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertLessEqual(self.elapsed, 9)
        self.assertEqual(self.enters, [])


    def test_a_replacement_process_cannot_inherit_the_turn_written_during_submission(self) -> None:
        self.submit_on_type = True

        def recipient(_session: str) -> herdr.PromptRecipientProcess:
            return (herdr.PromptRecipientProcess(34567, "replacement-process") if self.typed
                    else herdr.PromptRecipientProcess(23456, "first-recipient"))

        with patch.object(herdr, "prompt_recipient_process", side_effect=recipient):
            outcome = self.submit()
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertIsInstance(cast(herdr.PromptSubmitted, outcome).process, herdr.PromptRecipientUnavailable)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [])

    def test_matching_turn_before_typing_confirms_submission_with_changed_recipient(self) -> None:
        self.write_turn("resume the saved work")
        first = herdr.PromptRecipientProcess(23456, "fixture-prompt-recipient")
        replacement = herdr.PromptRecipientProcess(23457, "replacement-process")
        with patch.object(herdr, "prompt_recipient_process", side_effect=[first, replacement]):
            outcome = self.submit()
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertIsInstance(cast(herdr.PromptSubmitted, outcome).process, herdr.PromptRecipientUnavailable)
        self.assertEqual((self.typed, self.enters), ([], []))


    def test_an_unsubmitted_input_gets_at_most_three_enter_retries(self) -> None:
        self.assertIsInstance(self.submit(), herdr.PromptNotSubmitted)
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.enters, [("destination:p1", ("Enter",))] * 3)
        self.assertLessEqual(self.elapsed, 30)


    def test_enter_retry_uses_the_real_target_check_and_key_transport(self) -> None:
        self.submit_on_enter = 1
        commands: list[tuple[str, ...]] = []

        def transport(*arguments: str, deadline: float = math.inf) -> str:
            del deadline
            commands.append(arguments)
            if arguments[:2] == ("pane", "send-keys"):
                self.enter_prompt(arguments[2], *arguments[3:])
                return "{}"
            return self.read_screen(*arguments)

        self.stop_key_transport()
        with patch.object(self.client, "run", side_effect=transport):
            outcome = self.submit()
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual([row for row in commands if row[:2] == ("pane", "send-keys")],
                         [("pane", "send-keys", "destination:p1", "Enter")])
        self.assertEqual(len(self.typed), 1)

    def test_replacement_session_never_receives_the_selected_sessions_prompt(self) -> None:
        replacement = fixture_runtime_id("replacement-prompt-session")
        self.submit_on_type = True
        self.ready_at = 2
        with (patch.object(self.client, "panes", return_value=[
                  {"pane_id": "destination:p1", "session_id": replacement}]),
              patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(
                  pane_reader.PaneSessionReport(replacement), "replacement-generation", {}))):
            outcome = self.submit()
        self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
        self.assertEqual(self.typed, [])
        self.assertEqual(self.enters, [])


@final
class LaunchDestinationTests(StaffTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        proc = self.root / "proc"
        proc.mkdir()
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HERDR_PROC": str(proc), "HERDR_BIN": MISSING_HERDR_BIN,
            "XDG_CONFIG_HOME": str(self.root / "config"), "XDG_STATE_HOME": str(self.root / "state"),
        })))
        _ = self.enterContext(patch.object(pane_reader, "_PLATFORM", "linux"))
        _ = self.enterContext(patch.object(herdr, "_startup_processes", return_value=herdr.PaneAtShell()))

    def test_restart_startups_share_a_pane_read_until_the_next_poll(self) -> None:
        client = herdr.Herdr("agents")
        clock = [1.0]
        batch = herdr.RestartStartupBatch(2, lambda _identity, _step, _elapsed: None)
        with (patch.object(time, "monotonic", side_effect=lambda: clock[0]),
              patch.object(client, "listed", return_value=[{"pane_id": "first"}, {"pane_id": "second"}]) as listed,
              patch.object(pane_launch, "read", return_value={}),
              batch.admit() as first, batch.admit() as second):
            first.submitted()
            second.submitted()
            self.assertEqual(first.observe(client, "first", "claude"), {"pane_id": "first"})
            self.assertEqual(second.observe(client, "second", "codex"), {"pane_id": "second"})
            listed.assert_called_once()
            clock[0] += herdr.PANE_POLL_SECONDS
            _ = first.observe(client, "first", "claude")
            _ = second.observe(client, "second", "codex")
            self.assertEqual(listed.call_count, 2)

    def test_restart_launch_capacity_returns_at_the_hook_before_composer_readiness(self) -> None:
        client = herdr.Herdr("agents")
        clock = [1.0]
        identity = fixture_runtime_id("history-load")
        events: list[tuple[str, str, float]] = []

        def record(session: str, step: str, elapsed: float) -> None:
            events.append((session, step, elapsed))

        batch = herdr.RestartStartupBatch(1, record)
        with (patch.object(time, "monotonic", side_effect=lambda: clock[0]),
              patch.object(client, "listed", return_value=[
                  {"pane_id": "first", "agent": "claude", "agent_status": "starting", "interactive_ready": False}]),
              patch.object(pane_launch, "read", return_value={}) as publications,
              batch.admit() as first):
            first.identity = identity
            first.submitted()
            clock[0] += 1
            _ = first.observe(client, "first", "claude")
            self.assertFalse(batch.admission.acquire(blocking=False))
            clock[0] += 1
            entry = pane_launch.launch("first", identity, str(self.root), {}, [], kind="claude")
            entry["written_at"] = (first.sent_at + timedelta(seconds=2)).isoformat()
            publications.return_value = {"first": entry}
            _ = first.observe(client, "first", "claude")
            with batch.admit() as second:
                self.assertFalse(batch.admission.acquire(blocking=False))
                self.assertNotIn("first valid composer", first.steps)
                clock[0] += 1
                first.composer_ready()
                self.assertFalse(batch.admission.acquire(blocking=False))
                second.release()
        self.assertEqual(events, [(identity, "native load observed", 1.0), (identity, "hook publication", 2.0),
                                  (identity, "first valid composer", 3.0)])

    def test_restart_waits_to_read_a_composer_until_the_pane_accepts_input(self) -> None:
        client = herdr.Herdr("agents")
        clock = [1.0]
        composer_times: list[float] = []
        identity = fixture_runtime_id("ready-restart")
        batch = herdr.RestartStartupBatch(1, lambda _identity, _step, _elapsed: None)

        def advance(seconds: float) -> None:
            clock[0] += seconds

        def panes(*_args: object, **_options: object) -> list[dict[str, object]]:
            return [{"pane_id": "p1", "terminal_id": "t1", "agent": "claude",
                     "agent_status": "idle", "interactive_ready": clock[0] >= 2}]

        def composer(_pane: str) -> herdr.ComposerInput:
            composer_times.append(clock[0])
            return herdr.ComposerInput("")

        with (patch.object(time, "monotonic", side_effect=lambda: clock[0]),
              patch.object(time, "sleep", side_effect=advance),
              patch.object(client, "listed", side_effect=panes),
              patch.object(client, "composer", side_effect=composer),
              patch.object(client, "command_terminal", return_value="t1"),
              patch.object(client, "run_in_pane"),
              patch.object(client, "run"),
              patch.object(client, "result", return_value={"agent": {"pane_id": "p1", "terminal_id": "t1"}}) as reads,
              batch.admit() as load):
            load.identity = identity
            outcome = client.start_agent("fixture", "p1", "claude", ["--resume", identity],
                                         herdr.NoOpeningPrompt(), 4000)
        self.assertIsInstance(outcome, herdr.PromptSubmissionNotRequired)
        self.assertEqual(len(composer_times), 1)
        self.assertGreaterEqual(composer_times[0], 2)
        self.assertEqual(reads.call_args_list, [call("agent", "get", "fixture")])

    def test_cold_restart_replay_completes_the_first_report_for_84_rows(self) -> None:
        client = herdr.Herdr("agents")
        clock = [0.0]
        limit = 4
        count = 84
        stages = ("stop", "native", "hook", "composer", "restore")
        stop_times = [0] * 7 + [12 + index // 2 for index in range(76)] + [90]

        def replay(shared: bool) -> dict[str, float]:
            rows: dict[str, dict[str, object]] = {}
            publications: dict[str, pane_launch.PaneLaunch] = {}
            loads: dict[int, herdr.RestartNativeLoad] = {}
            waiting: list[int] = []
            events = [(stop_times[index] if shared else max(stop_times), index, "stop") for index in range(count)]
            heapq.heapify(events)
            last: dict[str, float] = {}
            reports: set[int] = set()
            measured: set[tuple[str, str]] = set()
            batch = herdr.RestartStartupBatch(limit, lambda identity, step, _: measured.add((identity, step)))

            def listed_rows(*_args: object, **_options: object) -> list[dict[str, object]]:
                return list(rows.values())

            def read_publications(_path: Path) -> dict[str, pane_launch.PaneLaunch]:
                return dict(publications)

            with (patch.object(time, "monotonic", side_effect=lambda: clock[0]),
                  patch.object(client, "listed", side_effect=listed_rows),
                  patch.object(pane_launch, "read", side_effect=read_publications)):
                while events:
                    at = events[0][0]
                    clock[0] = float(at)
                    due: list[tuple[int, str]] = []
                    while events and events[0][0] == at:
                        _, index, stage = heapq.heappop(events)
                        due.append((index, stage))
                    for index, stage in due:
                        last[stage] = clock[0]
                        pane = f"pane-{index}"
                        kind = "claude" if index % 2 else "codex"
                        identity = f"saved-{index}"
                        if stage == "stop":
                            waiting.append(index)
                        elif stage == "native":
                            rows[pane] = {"pane_id": pane, "agent": kind, "agent_status": "starting"}
                        elif stage == "hook" and shared:
                            launch = pane_launch.launch(pane, identity, str(self.root), {}, [], kind=kind)
                            launch["written_at"] = (loads[index].sent_at + timedelta(seconds=5)).isoformat()
                            publications[pane] = launch
                        elif stage == "composer" and shared:
                            loads[index].composer_ready()
                        elif stage == "restore":
                            reports.add(index)
                            del loads[index]
                    if shared:
                        for index, stage in due:
                            if stage in ("native", "hook"):
                                _ = loads[index].observe(client, f"pane-{index}", "claude" if index % 2 else "codex")
                    while waiting:
                        if shared and not batch.admission.acquire(blocking=False):
                            break
                        if not shared and len(loads) == 16:
                            break
                        selected = waiting.pop(0)
                        load = herdr.RestartNativeLoad(batch)
                        load.identity = f"saved-{selected}"
                        load.submitted()
                        loads[selected] = load
                        # Sixteen cold loads share the disk in the old scheduler.
                        history = 5 if shared else 20
                        for elapsed, step in ((2, "native"), (history, "hook"), (history + 3, "composer"),
                                              (history + 8, "restore")):
                            heapq.heappush(events, (at + elapsed, selected, step))
            self.assertEqual(len(reports), count)
            if shared:
                self.assertEqual({identity for identity, step in measured if step == "first valid composer"},
                                 {f"saved-{index}" for index in range(count)})
            return last

        before, after = replay(False), replay(True)
        self.assertGreater(before["restore"], 180)
        self.assertLess(after["restore"], 180)
        print("Cold restart replay, fake seconds to last row.", file=sys.__stdout__)
        for stage in stages:
            print(f"{stage}: {before[stage]:.1f} before, {after[stage]:.1f} after", file=sys.__stdout__)

    def test_restart_runs_both_agents_in_a_fresh_scope_in_the_saved_terminal(self) -> None:
        client = herdr.Herdr("fixture")
        identity = fixture_runtime_id("scoped-restart")
        reason = "Memory is high. A reason can contain 'quotes' and $text."
        place = herdr.ScopedRestartPane.for_agent("w1:p2", "saved", identity, reason)
        prepared = herdr.PreparedAgentEnvironment(self.root, {})
        start_time = 1.0
        for kind, selector in (("claude", "--resume"), ("codex", "resume")):
            agent = {"agent": kind, "agent_status": "idle", "terminal_id": place.terminal, "pane_id": place.pane}
            row: pane_reader.PaneIdentity = {"pane_id": place.pane, "terminal_id": place.terminal,
                                       "workspace_id": "w1", "label": "fixture", "session_id": identity}
            pane_commands: list[str] = []

            def run(*arguments: str) -> str:
                if arguments[:3] == ("pane", "run", place.pane):
                    pane_commands.append(arguments[3])
                    if len(pane_commands) == 1:
                        run_scope_preamble(arguments[3])
                return ""

            with (self.subTest(kind=kind),
                  fake_current_scope(self.root / kind, "saved.scope") as updates,
                  patch.object(time, "monotonic", side_effect=lambda: start_time),
                  patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
                  patch.object(herdr, "trust_claude_launch"),
                  patch.object(nix_env, "caller_claude_program", return_value="/fixture/claude"),
                  patch.object(client, "result", return_value={"agent": agent}),
                  patch.object(client, "pane_row", return_value=row),
                  patch.object(client, "run", side_effect=run),
                  patch.object(client, "read", return_value="fixture% "),
                  patch.object(herdr, "check_target", return_value=True),
                  patch.object(client, "run_in_pane", wraps=client.run_in_pane) as shell,
                  patch.object(client, "start_command") as ordinary,
                  patch.object(client, "open_tab") as open_tab,
                  patch.object(client, "composer", return_value=herdr.ComposerInput("")),
                  patch.object(client, "check_command_target") as target,
                  patch.object(client, "codex_launch", return_value={"name": "idle"}),
                  patch.object(pane_launch, "write")):
                started = herdr.launch_prepared_agent(client.session, place, prepared, kind, [selector, identity],
                    herdr.NoOpeningPrompt(), 1000, agent="idle", client=client)
                self.assertIsInstance(started.outcome, herdr.PromptSubmissionNotRequired)
                self.assertEqual(started.pane, place.pane)
                ordinary.assert_not_called()
                open_tab.assert_not_called()
                target.assert_called_once_with(place.pane, place.terminal, target=identity, codex=kind == "codex")
                self.assertEqual(shell.call_count, 2)
                properties = agent_memory_properties(runtime=True)
                self.assertEqual(updates.read_text().splitlines(),
                                 [" ".join(["--user", "set-property", "--runtime", "saved.scope", *properties])])
                invocation = shell.call_args
                self.assertEqual(invocation.args[0], place.pane)
                self.assertEqual(invocation.kwargs["terminal"], place.terminal)
                command = cast(list[str], invocation.args[1])
                self.assertEqual(command[4], f"Restarting this session. {reason}")
                helper = Path(agent_scope.__file__).resolve()
                self.assertEqual(command[5:9], [str(helper.with_name("py")), str(helper), "run", "--"])
                arguments = command[9:]
                self.assertEqual(arguments[-2:], [selector, identity])
                if kind == "codex":
                    self.assertIn("--no-daemon", arguments)
                self.assertEqual(len(pane_commands), 2)
                self.assertIn(shlex.join(command), pane_commands[1])
                with (patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)),
                      patch.object(os, "execvp") as exec_scope):
                    _ = agent_scope.main(command[7:])
                scoped = cast(list[str], exec_scope.call_args.args[1])
                separator = scoped.index("--")
                scope = scoped[:separator]
                self.assertIn("--scope", scope)
                for setting in (*properties, "OOMPolicy=continue"):
                    self.assertIn(f"--property={setting}", scope)
                self.assertEqual(scoped[separator + 1:], arguments)

    def test_agent_launches_update_only_the_destination_scope(self) -> None:
        reused = herdr.ExistingPane("target", "terminal")
        for name, family, destination, worker, high, refused in (
            ("restart", "claude", reused, False, "6", False),
            ("resume", "codex", reused, False, "6", False),
            ("account-move", "claude", reused, False, "6", False),
            ("profile-switch", "codex", herdr.ProfileSwitchPaneLaunch("target", "terminal"), False, "6", False),
            ("worker-restore", "codex", reused, True, "6", False),
            ("claude-clone", "claude", herdr.ForkTab("source", "clone"), False, "6", False),
            ("codex-clone", "codex", herdr.ForkTab("source", "clone"), False, "6", False),
            ("uncapped", "codex", reused, False, "max", False),
            ("refused", "claude", reused, False, "6", True),
        ):
            with (self.subTest(launch=name),
                  fake_current_scope(self.root / name, "target.scope", high=high, refused=refused) as updates,
                  redirect_stderr(io.StringIO()) as errors):
                client = herdr.Herdr("agents")
                want = " ".join(["--user", "set-property", "--runtime", "target.scope",
                                 *agent_memory_properties(runtime=True)])
                applied: list[str] = []

                def run(*args: str) -> str:
                    if args == ("pane", "send-keys", "target", "ctrl+g"):
                        return ""
                    self.assertEqual(args[:3], ("pane", "run", "target"))
                    run_scope_preamble(args[3])
                    applied.append("target")
                    return ""

                def start(*_args: object, **_options: object) -> herdr.PromptSubmissionNotRequired:
                    self.assertEqual(applied, ["target"])
                    if high == "max":
                        self.assertFalse(updates.exists())
                    else:
                        self.assertEqual(updates.read_text().splitlines(), [want])
                    return herdr.PromptSubmissionNotRequired()

                prepared = herdr.PreparedAgentEnvironment(self.root, {"UNIT_TEAM_ROLE": "worker"} if worker else {})
                with (patch.object(client, "run", side_effect=run),
                      patch.object(client, "read", return_value="fixture% "),
                      patch.object(client, "panes", return_value=[{"pane_id": "target", "terminal_id": "terminal"}]),
                      patch.object(client, "pane_row", return_value={"pane_id": "target", "terminal_id": "terminal"}),
                      patch.object(client, "command_terminal", return_value="terminal"),
                      patch.object(client, "open_tab", return_value=herdr.PlacedForkTab("target", "terminal")),
                      patch.object(client, "start_agent", side_effect=start),
                      patch.object(herdr, "start_agent", side_effect=start),
                      patch.object(herdr, "trust_claude_launch"),
                      patch.object(herdr, "check_target", return_value=True)):
                    result = herdr.launch_prepared_agent("agents", destination, prepared,
                        family, [], herdr.NoOpeningPrompt(), 5000, agent=name, client=client)
                self.assertEqual(result.pane, "target")
                self.assertIsInstance(result.outcome, herdr.PromptSubmissionNotRequired)
                self.assertEqual(errors.getvalue().splitlines(), [
                    "agent_scope: target.scope: stderr: refused the update"] if refused else [])

    def test_a_staff_resume_uses_the_program_of_the_conversation(self) -> None:
        member = fixture_member("showrunner", name="resume-family")
        cases: tuple[tuple[member_launch.Family, list[str], str], ...] = (
            ("claude", ["--resume", member.current_session], "claude"), ("codex", ["resume", member.current_session], "codex"),
            ("claude", ["--session-id", member.current_session], "assigned"))
        for family, arguments, expected in cases:
            with (self.subTest(family=family, arguments=arguments),
                  patch.object(member_launch, "configured_launch",
                               side_effect=member_launch.LaunchConfigurationRefused("fixture")) as configured):
                result = herdr.launch_prepared_agent("agents", herdr.NewTab("showrunners", member.name),
                    herdr.PreparedAgentEnvironment(self.root, {}), family, arguments, herdr.NoOpeningPrompt(), 5000,
                    agent=member.id)
            self.assertEqual(result.outcome, herdr.AgentNotStarted("fixture"))
            configured.assert_called_once_with(member.id, worker_family=family, resume_family=expected)

    def test_each_later_codex_start_of_a_member_sets_its_staff_id_and_launch_mark_in_the_pane(self) -> None:
        member = fixture_member("showrunner", name="codex-start")
        destinations: tuple[tuple[str, herdr.ExistingPane, list[str]], ...] = (
            ("resume and account move", herdr.ExistingPane("target", "terminal"), ["resume", member.current_session]),
            ("restart", herdr.ScopedRestartPane("target", "terminal", member.current_session, "fixture", lambda: None),
             ["resume", member.current_session]),
            ("program change", herdr.ProfileSwitchPaneLaunch("target", "terminal"), []),
        )
        for name, destination, arguments in destinations:
            sourced: list[str] = []

            def run_in_pane(_pane: str, command: list[str], *, terminal: str = "") -> None:
                self.assertEqual(terminal, "terminal")
                if command[0] == ".":
                    sourced.append(Path(command[1]).read_text(encoding="utf-8"))

            client = herdr.Herdr("agents")
            row = {"pane_id": "target", "terminal_id": "terminal"}
            with (self.subTest(launch=name), layout_codex_launch(self.root) as configured,
                  patch.object(client, "run_in_pane", side_effect=run_in_pane),
                  patch.object(client, "panes", return_value=[row]), patch.object(client, "pane_row", return_value=row),
                  patch.object(client, "command_terminal", return_value="terminal"),
                  patch.object(herdr, "check_target", return_value=True),
                  patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
                  patch.object(client, "start_agent", return_value=herdr.PromptSubmissionNotRequired()),
                  patch.object(herdr, "start_agent", return_value=herdr.PromptSubmissionNotRequired())):
                # The caller removes the inherited id before each start.
                prepared = herdr.PreparedAgentEnvironment(self.root, {"PATH": os.defpath}, frozenset({"STAFF_ID"}))
                result = herdr.launch_prepared_agent("agents", destination, prepared, "codex", arguments,
                    herdr.NoOpeningPrompt(), 5000, agent=member.id, configured=configured, client=client)
                self.assertIsInstance(result.outcome, herdr.PromptSubmissionNotRequired)
                shell = subprocess.run(["/bin/sh", "-c", f'{sourced[0]}\nprintf "%s %s" "$STAFF_ID" "$HERDR_AGENT_PANE"'],
                                       env={"PATH": os.environ["PATH"], "STAFF_ID": "old"},
                                       capture_output=True, text=True, check=True)
                self.assertEqual(shell.stdout, f"{member.id} 1")

    def test_worker_launch_refuses_before_creating_a_pane_during_reboot(self) -> None:
        from scripts.herdr import test_worker_panes, worker_panes

        launch = herdr.launch_prepared_agent
        case = test_worker_panes.WorkerPaneTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        lock = herdr.reboot_lock_path()
        lock.parent.mkdir(parents=True, exist_ok=True)
        with (lock.open("a") as external,
              patch.object(herdr, "launch_prepared_agent", side_effect=launch) as attempted,
              patch.object(herdr, "start_agent", side_effect=AssertionError("Started during reboot")) as started):
            fcntl.flock(external, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = case.start()
        attempted.assert_called_once()
        started.assert_not_called()
        self.assertIsInstance(result, worker_panes.UncertainWorker)
        assert isinstance(result, worker_panes.UncertainWorker)
        self.assertTrue(result.reason.endswith("A reboot is running; wait for it to end."), result.reason)
        self.assertEqual(case.world.commands, [])
        self.assertEqual(staff.snapshot().find(kind="worker", parent=case.parent_id), [])

    def test_the_same_server_uses_one_lock_across_state_homes(self) -> None:
        path = self.root / "config/herdr/sessions/agents/reboot.lock"
        with herdr.reboot_lock(exclusive=True):
            self.assertTrue(path.is_file())
            with (patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "other-state")}),
                  patch.object(os, "getpid", return_value=os.getpid() + 1),
                  self.assertRaises(herdr.RebootLockBusy), herdr.reboot_lock()):
                self.fail("A different state folder passed the server lock")
        self.assertFalse((self.root / "other-state").exists())

    def test_nested_shared_lock_reuses_the_process_descriptor(self) -> None:
        def nested() -> None:
            with herdr.reboot_lock():
                pass

        with patch.object(fcntl, "flock", wraps=fcntl.flock) as flock:
            with herdr.reboot_lock(), ThreadPoolExecutor(max_workers=1) as pool:
                nested()
                pool.submit(nested).result(timeout=5)
                with self.assertRaises(herdr.RebootLockBusy), herdr.reboot_lock(exclusive=True):
                    self.fail("A shared lock must not become exclusive")
            flock.assert_called_once()
        with herdr.reboot_lock(exclusive=True):
            pass

    def test_main_home_resume_skips_the_account_question_after_a_numbered_account(self) -> None:
        identity = fixture_runtime_id("standalone-on-numbered-account")
        _ = staff.create_session("solo", identity, staff.SessionLaunchFolder("natedev", self.root),
                                 staff.SessionHome(self.root / "home/.claude2"))
        dialog = "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG"
        prepared = herdr.PreparedAgentEnvironment(self.root, {}, frozenset({"CLAUDE_CONFIG_DIR", dialog}))
        with (patch.object(herdr, "Herdr", return_value=Mock(spec=herdr.Herdr)),
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(herdr, "open_tab", return_value="solo-pane") as opened,
              patch.object(herdr, "start_agent", return_value=herdr.PromptSubmissionNotRequired())):
            _ = herdr.launch_prepared_agent("agents", herdr.NewTab("solo", "solo"), prepared,
                "claude", ["--resume", identity, "-n", "solo"], herdr.NoOpeningPrompt(), 1000, agent="solo")
        environment = cast(dict[str, str], opened.call_args.args[4])
        self.assertNotIn("CLAUDE_CONFIG_DIR", environment)
        self.assertEqual(environment[dialog], "1")

    def test_declined_resume_explains_manual_prompt_recovery(self) -> None:
        prepared = herdr.PreparedAgentEnvironment(self.root, {})
        client = cast(herdr.Herdr, Mock())
        outcome = herdr.PromptNotSubmitted("prompt target is unknown", state="not_sent")
        with (patch.object(herdr, "trust_claude_launch"),
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(herdr, "start_agent", return_value=outcome),
              patch.object(herdr, "open_tab", return_value="retained-pane")):
            result = herdr.launch_prepared_agent("agents", herdr.NewTab("units", "unit"), prepared,
                "claude", ["--resume", fixture_runtime_id("retained-resume")],
                herdr.OpeningPrompt("continue"), 1000, agent="unit", client=client)
        assert isinstance(result.outcome, herdr.PromptNotSubmitted)
        self.assertIn("resume prompt was not sent", result.outcome.reason)
        self.assertIn("Check the retained pane and send the resume prompt by hand.", result.outcome.reason)

    def test_fork_launch_uses_a_new_tab_while_the_source_session_runs(self) -> None:
        source = fixture_runtime_id("fork-source")
        _ = staff.ensure("showrunner", name="source", runtime_id=source)
        client = Mock(spec=herdr.Herdr)
        opened = cast(Mock, client.open_tab)
        opened.return_value = herdr.PlacedForkTab("w1:p2", "fork-terminal")
        cast(Mock, client.command_terminal).return_value = "fork-terminal"
        started = cast(Mock, client.start_agent)
        started.return_value = herdr.PromptSubmissionNotRequired()
        sourced = capture_sourced(client)
        prepared = herdr.PreparedAgentEnvironment(self.root, {"HOME": str(self.root)},
                                                  frozenset({"CLAUDE_CONFIG_DIR"}))
        arguments = ["--resume", source, "--fork-session", "-n", "clone"]
        with (patch.object(herdr, "trust_claude_launch"),
              patch.object(herdr, "_tab_staff") as membership,
              patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("claude", (1,))) as live):
            launched = herdr.launch_prepared_agent("agents", herdr.ForkTab("w1:p1", "clone"),
                prepared, "claude", arguments, herdr.NoOpeningPrompt(), 5000, agent="clone", client=client)
        self.assertEqual(launched.pane, "w1:p2")
        live.assert_not_called()
        membership.assert_not_called()
        opened.assert_called_once()
        self.assertEqual(cast(str, opened.call_args.kwargs["after_pane"]), "w1:p1")
        setup = cast(Mock, client.run_in_pane).call_args
        assert setup is not None
        self.assertEqual(setup.kwargs["terminal"], "fork-terminal")
        self.assertEqual(cast(list[str], setup.args[1])[0], ".")
        command = sourced[-1]
        result = subprocess.run([BASH_BINARY, "-c", command + 'printf "%s" "${CLAUDE_CONFIG_DIR-unset}"'],
                                env={"CLAUDE_CONFIG_DIR": "/server/account"}, text=True,
                                capture_output=True, check=True)
        self.assertEqual(result.stdout, "unset")
        self.assertIn(f"export HOME={self.root}", command)
        self.assertIn(f"{pane_launch.CLAUDE_FORK_NAME_ENV}=clone", command)
        started.assert_called_once_with("clone", "w1:p2", "claude", arguments, herdr.NoOpeningPrompt(), 5000,
            publication=herdr.LaunchPublicationTiming.AFTER_FORK_CHECKS,
            claude_pane=herdr.ClaudePaneLaunch(session_folder.FolderOwner.UNSTAFFED, "fork-terminal"))

    def test_failed_fork_closes_only_its_terminal_on_the_source_server(self) -> None:
        client = herdr.Herdr("private")
        source = "w1:p1"
        fork = "w1:p2"
        panes: dict[str, pane_reader.PaneIdentity] = {
            source: {"pane_id": source, "terminal_id": "source-terminal", "workspace_id": "w1", "session_id": "source"},
            fork: {"pane_id": fork, "terminal_id": "fork-terminal", "workspace_id": "w1", "session_id": None},
        }

        def run(*arguments: str) -> str:
            self.assertEqual(arguments, ("pane", "close", fork))
            del panes[fork]
            return ""

        failure = herdr.AgentNotStarted("fixture start failed")
        with (patch.object(herdr, "trust_claude_launch"),
              patch.object(herdr, "shared_session", return_value="shared"),
              patch.object(herdr, "stop_session") as stop,
              patch.object(herdr, "start_agent", return_value=failure),
              patch.object(client, "open_tab", return_value=herdr.PlacedForkTab(fork, "fork-terminal")),
              patch.object(client, "pane_row", side_effect=panes.__getitem__),
              patch.object(client, "panes", side_effect=lambda: list(panes.values())),
              patch.object(client, "run_in_pane"),
              patch.object(client, "start_agent", return_value=failure),
              patch.object(client, "run", side_effect=run) as closed):
            result = herdr.launch_prepared_agent(client.session, herdr.ForkTab(source, "clone"),
                herdr.PreparedAgentEnvironment(self.root, {}), "claude", [], herdr.NoOpeningPrompt(),
                1_000, agent="clone", client=client)
        self.assertIs(result.outcome, failure)
        closed.assert_called_once_with("pane", "close", fork)
        stop.assert_not_called()
        self.assertEqual(list(panes), [source])

    def test_failed_fork_tab_move_closes_only_the_created_terminal(self) -> None:
        client = herdr.Herdr("private")
        source = "w1:p1"
        fork = "w1:p3"
        panes: dict[str, pane_reader.PaneIdentity] = {
            source: {"pane_id": source, "terminal_id": "source-terminal", "workspace_id": "w1",
                     "tab_id": "w1:t1", "session_id": "source"},
        }

        def create(*arguments: str) -> dict[str, object]:
            self.assertEqual(arguments[:4], ("tab", "create", "--workspace", "w1"))
            panes[fork] = {"pane_id": fork, "terminal_id": "fork-terminal", "workspace_id": "w1",
                           "tab_id": "w1:t3", "session_id": None}
            return {"root_pane": {"pane_id": fork}, "tab": {"tab_id": "w1:t3"}}

        def run(*arguments: str) -> str:
            if arguments[:2] == ("pane", "close"):
                self.assertEqual(arguments, ("pane", "close", fork))
                del panes[fork]
            return ""

        tabs = [{"tab_id": "w1:t1"}, {"tab_id": "w1:t2"}]
        with (patch.object(client, "pane_row", side_effect=panes.__getitem__),
              patch.object(client, "panes", side_effect=lambda: list(panes.values())),
              patch.object(client, "listed", return_value=tabs),
              patch.object(client, "result", side_effect=create),
              patch.object(client, "run", side_effect=run),
              patch.object(client, "socket_request", side_effect=herdr_types.HerdrFailure("tab move refused")) as move,
              patch.object(client, "run_in_pane") as setup,
              self.assertRaisesRegex(herdr_types.HerdrFailure, "tab move refused")):
            _ = herdr.launch_prepared_agent(client.session, herdr.ForkTab(source, "clone"),
                herdr.PreparedAgentEnvironment(self.root, {}), "codex", ["fork", "source"],
                herdr.NoOpeningPrompt(), 1_000, agent="clone", client=client)
        move.assert_called_once_with("tab.move", tab_id="w1:t3", insert_index=1)
        setup.assert_not_called()
        self.assertEqual(list(panes), [source])

    def test_failed_fork_terminal_read_after_placement_closes_the_created_pane(self) -> None:
        client = LayoutHerdr("private")
        client.spaces.append(("w1", "fixture"))
        _ = client.add_tab("w1", herdr.LAYOUT_PLACEHOLDER)
        _ = client.add_tab("w1", herdr.LAYOUT_PLACEHOLDER)
        original = list(client.tabs)
        source = original[0]["pane_id"]
        command_terminal = client.command_terminal
        captured: list[tuple[str, str]] = []

        def read_terminal(pane: str) -> str:
            if captured:
                raise TimeoutError("terminal read timed out")
            terminal = command_terminal(pane)
            captured.append((pane, terminal))
            return terminal

        with (patch.object(client, "command_terminal", side_effect=read_terminal),
              patch.object(client, "run_in_pane") as setup,
              patch.object(client, "start_agent") as start,
              patch.object(client, "close_terminal_pane", wraps=client.close_terminal_pane) as close):
            result = herdr.launch_prepared_agent(client.session, herdr.ForkTab(source, "clone"),
                herdr.PreparedAgentEnvironment(self.root, {}), "codex", ["fork", "source"],
                herdr.NoOpeningPrompt(), 1_000, agent="clone", client=client)
        self.assertIsInstance(result.outcome, herdr.AgentNotStarted)
        (pane, terminal), = captured
        self.assertEqual(result.pane, pane)
        self.assertEqual(setup.call_args.kwargs["terminal"], terminal)
        start.assert_not_called()
        close.assert_called_once_with(pane, terminal)
        self.assertEqual(client.tabs, original)

    def test_fork_start_timeout_closes_the_verified_terminal(self) -> None:
        client = Mock(spec=herdr.Herdr)
        cast(Mock, client.open_tab).return_value = herdr.PlacedForkTab("w1:p2", "fork-terminal")
        cast(Mock, client.command_terminal).return_value = "fork-terminal"
        cast(Mock, client.start_agent).side_effect = subprocess.TimeoutExpired("agent start", 1)
        cast(Mock, client.close_terminal_pane).return_value = True
        diagnostic = io.StringIO()
        with redirect_stderr(diagnostic):
            result = herdr.launch_prepared_agent("fixture", herdr.ForkTab("w1:p1", "clone"),
                herdr.PreparedAgentEnvironment(self.root, {}), "codex", ["fork", "source"],
                herdr.NoOpeningPrompt(), 1_000, agent="clone", client=client)
        self.assertIsInstance(result.outcome, herdr.AgentNotStarted)
        self.assertIn("fork pane closed after start failed (start timed out)", diagnostic.getvalue())
        cast(Mock, client.close_terminal_pane).assert_called_once_with("w1:p2", "fork-terminal")

    def test_fork_writes_trust_to_the_file_selected_by_its_account_environment(self) -> None:
        home = self.root / "source-home"
        configured = home / ".claude"
        configured.mkdir(parents=True)
        client = Mock(spec=herdr.Herdr)
        cast(Mock, client.open_tab).return_value = herdr.PlacedForkTab("w1:p2", "fork-terminal")
        cast(Mock, client.command_terminal).return_value = "fork-terminal"
        cast(Mock, client.start_agent).return_value = herdr.PromptSubmissionNotRequired()
        for account in ({}, {"CLAUDE_CONFIG_DIR": str(configured)}):
            with self.subTest(account=account):
                target = (configured if account else home) / ".claude.json"
                alternate = (home if account else configured) / ".claude.json"
                result = herdr.launch_prepared_agent("fixture", herdr.ForkTab("w1:p1", "clone"),
                    herdr.PreparedAgentEnvironment(self.root, {"HOME": str(home), **account}),
                    "claude", ["--fork-session"], herdr.NoOpeningPrompt(), 1_000, agent="clone", client=client)
                self.assertIsInstance(result.outcome, herdr.PromptSubmissionNotRequired)
                self.assertFalse(target.exists())
                self.exec_pane(self.root, {"HOME": str(home), **account})
                self.assertIsInstance(herdr.claude_trust(self.root, target), herdr.Trusted)
                self.assertFalse(alternate.exists())
                target.unlink()

    def test_codex_fork_leaves_its_source_launch_untouched_until_verification(self) -> None:
        client = herdr.Herdr("private")
        source = fixture_runtime_id("codex-source")
        fork = "w1:p2"
        arguments = ["fork", source]
        wrong = pane_launch.launch(fork, source, str(self.root), {}, ["codex", *arguments], kind="codex")
        with (patch.object(herdr, "Herdr", return_value=client),
              patch.object(client, "open_tab", return_value=herdr.PlacedForkTab(fork, "fork-terminal")),
              patch.object(client, "command_terminal", return_value="fork-terminal"),
              patch.object(client, "run_in_pane"),
              patch.object(client, "start_command", return_value=subprocess.CompletedProcess([], 0, "", "")) as start,
              patch.object(client, "codex_launch", return_value=wrong),
              patch.object(pane_launch, "write") as publish):
            result = herdr.launch_prepared_agent(client.session, herdr.ForkTab("w1:p1", "clone"),
                herdr.PreparedAgentEnvironment(self.root, {}), "codex", arguments, herdr.NoOpeningPrompt(),
                1_000, agent="clone", client=client)
        self.assertIsInstance(result.outcome, herdr.PromptSubmissionNotRequired)
        start.assert_called_once()
        self.assertEqual(cast(list[str], start.call_args.args[0])[-3:], ["--no-daemon", "fork", source])
        publish.assert_not_called()

    def test_codex_environment_drops_only_a_claude_session_folder(self) -> None:
        folder = str(self.root / "running-claude")
        marker = session_folder.FOLDER_ENV
        removed = frozenset({"TMPDIR", marker})
        none: frozenset[str] = frozenset()
        for environment, inherited, expected, removals in (
                ({"TMPDIR": folder, marker: "running-claude", "KEEP": "1"}, {}, {"KEEP": "1"}, removed),
                ({"TMPDIR": folder}, {"TMPDIR": folder, marker: "running-claude"}, {}, removed),
                ({"TMPDIR": "/chosen"}, {"TMPDIR": folder, marker: "running-claude"}, {"TMPDIR": "/chosen"}, none)):
            with self.subTest(environment=environment), patch.dict(os.environ, inherited):
                prepared = herdr.codex_environment(herdr.PreparedAgentEnvironment(self.root, environment))
                self.assertEqual(prepared.env, expected)
                self.assertEqual(prepared.unset_environment & removed, removals)

    def test_a_long_environment_with_a_quote_reaches_the_pane_shell(self) -> None:
        value = "it's " + "x" * 20_000
        environment = {"PATH": os.defpath, "LONG_FIXTURE": value}
        client = Mock(spec=herdr.Herdr)
        cast(Mock, client.panes).return_value = [{"pane_id": "launched-pane", "terminal_id": "terminal"}]
        typed: list[str] = []
        sourced: list[str] = []

        def run_in_pane(_pane: str, command: list[str], **_options: str) -> None:
            typed.append(shlex.join(command))
            sourced.append(Path(command[1]).read_text(encoding="utf-8"))

        cast(Mock, client.run_in_pane).side_effect = run_in_pane
        with (patch.object(herdr, "Herdr", return_value=client),
              patch.object(herdr, "start_agent", return_value=herdr.PromptSubmissionNotRequired())):
            _ = herdr.launch_prepared_agent("agents", herdr.ExistingPane("launched-pane", "terminal"),
                herdr.PreparedAgentEnvironment(self.root, environment), "codex", [],
                herdr.NoOpeningPrompt(), 5000, agent="existing")
        self.assertLess(len(typed[0]), 512)
        script = Path(shlex.split(typed[0])[1])
        self.assertEqual(sourced[0], script.read_text(encoding="utf-8"))
        shell = subprocess.run([shutil.which("zsh") or "/bin/zsh", "-dfi"],
            input=f'{typed[0]}\nprint -r -- "$LONG_FIXTURE"\n', cwd=self.root,
            env={**environment, **fixture_zsh_environment(), "PATH": os.environ["PATH"]},
            capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertIn(value, shell.stdout.splitlines(), shell.stderr)
        self.assertFalse(script.exists())

    def test_every_launch_keeps_the_shell_after_the_agent_returns(self) -> None:
        for kind in ("claude", "codex"):
            purposes = ("worker", "unit", "side", "existing") if kind == "codex" else ("worker", "unit", "side")
            for purpose in purposes:
                for setups in (1, 2):
                    with self.subTest(kind=kind, purpose=purpose, setups=setups):
                        environment = {"CLAUDE_CONFIG_DIR": str(self.root / "account"), "PATH": os.defpath}
                        inherited = ({"TMPDIR": str(self.root / "running-claude"), "CLAUDE_SESSION_FOLDER": "running-claude"}
                                     if kind == "codex" else {})
                        if kind == "codex" and purpose == "side":
                            environment["TMPDIR"] = inherited["TMPDIR"]
                        elif purpose != "existing":
                            environment.update(inherited)
                        prepared = herdr.PreparedAgentEnvironment(self.root, environment)
                        if purpose == "unit":
                            destination = herdr.NewTab("units", "unit")
                        elif purpose == "existing":
                            destination = herdr.ExistingPane("launched-pane", "terminal")
                        else:
                            destination = herdr.SplitPane("parent", "right", 0.5, purpose)
                        client = Mock(spec=herdr.Herdr)
                        cast(Mock, client.result).return_value = {"pane": {"pane_id": "launched-pane"}}
                        cast(Mock, client.panes).return_value = [{"pane_id": "launched-pane", "terminal_id": "terminal"}]
                        sourced = capture_sourced(client)
                        with (patch.dict(os.environ, inherited if purpose == "side" else {}),
                              patch.object(herdr, "Herdr", return_value=client),
                              patch.object(herdr, "open_tab", return_value="launched-pane") as opened,
                              patch.object(herdr, "start_agent", return_value=herdr.PromptSubmissionNotRequired())):
                            launched = herdr.launch_prepared_agent("agents", destination, prepared, kind, [],
                                herdr.NoOpeningPrompt(), 5000, agent=purpose)
                        self.assertEqual(launched.pane, "launched-pane")
                        started = pane_starts.read("agents").get("launched-pane")
                        self.assertEqual(started and started.name, None if purpose == "existing" else purpose)
                        if kind == "codex" and purpose == "unit":
                            pane_environment = cast(dict[str, str], opened.call_args.args[4])
                            self.assertTrue(pane_environment.keys().isdisjoint(inherited))
                        if kind == "codex" and isinstance(destination, herdr.SplitPane):
                            options = cast(tuple[str, ...], cast(Mock, client.result).call_args.args)
                            self.assertFalse(any(option.startswith(("TMPDIR=", "CLAUDE_SESSION_FOLDER=")) for option in options))
                        setup = (sourced[-1] + "\n") * setups
                        shell = subprocess.run([shutil.which("zsh") or "/bin/zsh", "-dfi"],
                            input=(f'{kind}() {{ print agent-returned; '
                                   'print -r -- "$TMPDIR $CLAUDE_SESSION_FOLDER"; return 23; }\n'
                                   f'{setup}{kind}\nprint shell-retained\n'),
                            cwd=self.root, env={**environment, **inherited, **fixture_zsh_environment()},
                            capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
                        self.assertIn("agent-returned", shell.stdout)
                        self.assertIn("shell-retained", shell.stdout)
                        self.assertEqual(shell.returncode, 0, shell.stderr)
                        if kind == "codex":
                            self.assertIn("agent-returned\n \n", shell.stdout)

    def test_quit_agent_accepts_a_shell_or_a_closed_worker_pane(self) -> None:
        from scripts.herdr import test_worker_panes, worker_panes

        for closure in ("shell", "before-row", "before-activity"):
            with self.subTest(closure=closure):
                case = test_worker_panes.WorkerPaneTests()
                case.setUp()
                self.addCleanup(case.doCleanups)
                opened = case.start()
                assert isinstance(opened, worker_panes.OpenWorker)
                if closure == "before-row":
                    case.world.exiting_panes.add(opened.pane)
                activity = case.world.pane_activity

                def read_activity(pane: str) -> herdr.PaneAtShell | herdr.PaneRunning:
                    if closure == "before-activity":
                        case.world.remove_pane(pane)
                        raise herdr_types.HerdrFailure("pane closed", "pane_not_found")
                    return activity(pane)

                with patch.object(case.world, "pane_activity", side_effect=read_activity):
                    case.world.quit_agent(opened.pane, opened.terminal, str(opened.row.current_session), 0.1)
                self.assertEqual(opened.pane not in case.world.locations, closure != "shell")
                self.assertNotIn(opened.pane, case.world.foreground)
                self.assertEqual(case.world.commands[-1], ("agent", "prompt", opened.pane,
                    script_prompt("/quit")))
                self.assertEqual(staff.snapshot().by_id(opened.row.id), opened.row)

    def exec_pane(self, folder: Path, environment: dict[str, str]) -> None:
        with (patch.object(Path, "cwd", return_value=folder), patch.object(os, "execvpe") as start,
              patch.object(accounts, "_launch_member", return_value=member_launch.LaunchWithoutStaff()),
              patch.object(session_folder, "configured_root", return_value=folder / "missing")):
            _ = accounts.exec_prepared_agent("claude", "claude", [], environment, prepared_pane=True)
        start.assert_called_once()

    def test_claude_launch_trusts_a_folder_without_a_trusting_account(self) -> None:
        account = self.root / "new-account"
        account.mkdir()
        folder = self.root / "new-folder"
        folder.mkdir()
        prepared = herdr.PreparedAgentEnvironment(folder, {"CLAUDE_CONFIG_DIR": str(account)})
        target = account / ".claude.json"

        def start(*_args: object, **_kwargs: object) -> herdr.PromptSubmissionNotRequired:
            self.assertFalse(target.exists())
            self.exec_pane(folder, {"CLAUDE_CONFIG_DIR": str(account)})
            self.assertIsInstance(herdr.claude_trust(folder, target), herdr.Trusted)
            return herdr.PromptSubmissionNotRequired()

        with (patch.object(herdr, "open_tab", return_value="worker-pane"),
              patch.object(herdr.Herdr, "run_in_pane"),
              patch.object(herdr, "start_agent", side_effect=start) as started):
            result = herdr.launch_prepared_agent("agents", herdr.NewTab("workers", "worker"),
                prepared, "claude", [], herdr.NoOpeningPrompt(), 5000, agent="worker")
        self.assertIsInstance(result.outcome, herdr.PromptSubmissionNotRequired)
        started.assert_called_once()

    def test_a_member_claude_launch_starts_in_the_member_session_folder(self) -> None:
        member = fixture_member("showrunner", name="boss")
        registry = self.root / "models.conf"
        _ = registry.write_text("[roles]\nshowrunner=claude:opus:high\n[claude.agents]\nopus=high\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "AGENT_NOTES_DIR": str(Path.home() / "launch-notes"), "MODELS_CONFIG_FILE": str(registry),
        })))
        create_staff_launch_claude_account("claude2", "claude2@example.invalid")
        account = self.root / "folder-account"
        account.mkdir()
        session_root = Path(os.environ["SESSION_TEMP_ROOT"])
        ready: dict[str, object] = {"agent": {
            "terminal_id": "terminal", "agent": "claude", "agent_status": "idle"}}
        program = self.root / "claude"
        published = self.root / "launch.json"
        _ = program.write_text(f"""#!{sys.executable}
import json, os, sys
with open({str(published)!r}, 'w') as output:
    json.dump([os.getcwd(), dict(os.environ), sys.argv[1:], __file__], output)
""")
        program.chmod(0o700)
        override = self.root / "overrides" / "custom-claude"
        override.parent.mkdir()
        _ = shutil.copy2(program, override)

        def report(*arguments: str) -> dict[str, object]:
            if arguments == ("pane", "list"):
                return {"panes": [{"pane_id": "unit-pane", "terminal_id": "terminal", "workspace_id": "w1"}]}
            kind, verb, target = arguments
            self.assertEqual((kind, verb), ("agent", "get"))
            if target != "unit-pane":
                raise herdr_types.HerdrFailure("unknown agent", "agent_not_found")
            return ready

        for case in ("missing root", "member", "unowned"):
            with self.subTest(case=case):
                if case == "member":
                    session_root.mkdir()
                cwd = self.root / ("independent" if case == "unowned" else "checkout")
                cwd.mkdir(exist_ok=True)
                name = "independent" if case == "unowned" else "boss"
                arguments = [] if case == "unowned" else ["--resume", str(member.current_session)]
                inherited = {key: value for key, value in os.environ.items() if key != session_folder.FOLDER_ENV}
                environment = {**inherited, "CLAUDE_CONFIG_DIR": str(account),
                               "PATH": os.pathsep.join((str(self.root), str(Path(GIT_BINARY).parent), os.defpath)),
                               "TMPDIR": str(self.root)}
                prepared = herdr.PreparedAgentEnvironment(cwd, environment)

                def run_in_shell(_pane: str, command: list[str], *, terminal: str = "", exit_marker: str = "") -> None:
                    self.assertEqual(terminal, "" if not exit_marker else "terminal")
                    if exit_marker:
                        _ = subprocess.run([sys.executable, *command], cwd=cwd, env=environment,
                                           check=True, capture_output=True, timeout=5)

                caller_override = ({"CLAUDE_BIN": override.name,
                                    "PATH": str(override.parent) + os.pathsep + os.environ.get("PATH", os.defpath)}
                                   if case == "member" else {})
                with (patch.dict(os.environ, caller_override),
                      patch.object(herdr, "open_tab", return_value="unit-pane"),
                      patch.object(herdr.Herdr, "run_in_pane", side_effect=run_in_shell) as shell,
                      patch.object(pane_reader.HerdrReader, "result", side_effect=report),
                      patch.object(herdr.Herdr, "composer", return_value=herdr.ComposerInput("")),
                      patch.object(pane_reader.HerdrReader, "run", return_value="") as run,
                      patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
                      patch.object(herdr.Herdr, "start_command") as direct):
                    launched = herdr.launch_prepared_agent("agents", herdr.NewTab("units", name), prepared, "claude",
                        arguments, herdr.NoOpeningPrompt(), 5000, agent=name)
                self.assertEqual(launched.outcome, herdr.PromptSubmissionNotRequired())
                direct.assert_not_called()
                self.assertFalse(any(call.args[1][0] == "export" for call in shell.call_args_list))
                run.assert_any_call("agent", "rename", "unit-pane", name)
                shell_cwd, claude_env, seen_args, binary = cast(tuple[str, dict[str, str], list[str], str],
                                                               json.loads(published.read_text()))
                self.assertEqual(shell_cwd, str(cwd))
                target = Path(claude_env["CLAUDE_CONFIG_DIR"]) / ".claude.json"
                self.assertTrue(target.is_relative_to(self.root) or target.is_relative_to(Path.home()))
                self.assertIsInstance(herdr.claude_trust(cwd, target), herdr.Trusted)
                self.assertEqual(Path(binary), override if caller_override else program)
                if case == "missing root":
                    self.assertNotIn(session_folder.FOLDER_ENV, claude_env)
                    self.assertEqual(claude_env["TMPDIR"], str(self.root))
                    continue
                identity = str(member.current_session)
                if case == "unowned":
                    identity = seen_args[seen_args.index("--session-id") + 1]
                    self.assertEqual(UUID(identity).version, 4)
                folder = session_root / name
                self.assertEqual(claude_env["TMPDIR"], str(session_folder.temp_folder(folder)))
                self.assertEqual(claude_env[session_folder.FOLDER_ENV], name)
                self.assertEqual(session_folder.folder_for(session_root, identity), folder)
                record = (session_folder.FolderRecord(owner=identity, session_id=identity) if case == "unowned"
                          else session_folder.FolderRecord(owner=str(member.id), session_id=identity, staff_owner=True))
                self.assertEqual(session_folder.read_record(folder), record)

    def test_failed_claude_trust_write_refuses_the_final_exec(self) -> None:
        account = self.root / "broken-account"
        account.mkdir()
        target = account / ".claude.json"
        write_text_atomic(target, "invalid JSON")
        with (patch.object(os, "execvpe") as start, patch.object(Path, "cwd", return_value=self.root),
              patch.object(accounts, "_launch_member", return_value=member_launch.LaunchWithoutStaff()),
              patch.object(session_folder, "configured_root", return_value=self.root / "missing"),
              self.assertRaisesRegex(accounts.AccountsError, "trust anomaly") as failure):
            _ = accounts.exec_prepared_agent("claude", "claude", [], {"CLAUDE_CONFIG_DIR": str(account)}, prepared_pane=True)
        start.assert_not_called()
        self.assertIn(str(target), str(failure.exception))
        self.assertIn("JSON", str(failure.exception))

    def test_launch_clears_cut_text_at_the_main_prompt(self) -> None:
        client = herdr.Herdr("agents")
        screen = 'fixture% cmd "open text'

        def run(*args: str, **_options: object) -> str:
            nonlocal screen
            if args == ("pane", "send-keys", "worker", "ctrl+g"):
                screen = "fixture% "
            elif args[:2] == ("pane", "read"):
                return screen
            elif args[:2] == ("pane", "run"):
                screen += args[3]
            return ""

        with (patch.object(herdr, "check_target", return_value=True),
              patch.object(client, "pane_row", return_value=pane_reader.NoPane("worker")),
              patch.object(client, "run", side_effect=run) as transport):
            client.run_in_pane("worker", ["claude", "--resume", "thread"])
        self.assertEqual(screen, "fixture% claude --resume thread")
        self.assertEqual([entry.args[1] for entry in transport.call_args_list], ["send-keys", "read", "run"])

    def test_launch_waits_for_zsh_to_redraw_after_ctrl_g(self) -> None:
        client = herdr.Herdr("agents")
        clock = StartupClock()
        with (patch.object(herdr, "check_target", return_value=True),
              patch.object(time, "monotonic", lambda: clock.elapsed),
              patch.object(time, "sleep", side_effect=clock.advance),
              patch.object(client, "pane_row", return_value=pane_reader.NoPane("worker")),
              patch.object(client, "run", side_effect=["", "quote> ", "cmdsubst dquote> ", "nate@natedev ~ ", ""]) as run):
            client.run_in_pane("worker", ["claude", "--resume", "thread"])
        self.assertEqual(clock.elapsed, 2 * herdr.PANE_POLL_SECONDS)
        self.assertEqual([entry.args[1] for entry in run.call_args_list], ["send-keys", "read", "read", "read", "run"])

    def test_launch_requires_a_clean_prompt_after_ctrl_g(self) -> None:
        client = herdr.Herdr("agents")
        clock = StartupClock()
        limit = 1.5 * herdr.PANE_POLL_SECONDS
        with (patch.object(herdr, "check_target", return_value=True),
              patch.object(time, "monotonic", lambda: clock.elapsed),
              patch.object(time, "sleep", side_effect=clock.advance),
              patch.object(pane_reader, "PROGRAM_TIMEOUT_SECONDS", limit),
              patch.object(client, "pane_row", return_value=pane_reader.NoPane("worker")),
              patch.object(client, "run", side_effect=["", "> ", "for> "]) as run):
            with self.assertRaisesRegex(herdr_types.HerdrFailure, "agents:worker.*clean shell prompt"):
                client.run_in_pane("worker", herdr.AgentLaunchCommand([".", "/fixture/launch"]))
        self.assertEqual(clock.elapsed, limit)
        self.assertEqual([entry.args[1] for entry in run.call_args_list], ["send-keys", "read", "read"])

    def test_an_agent_start_closes_its_worker_pane_in_the_background_after_the_agent_ends(self) -> None:
        client = herdr.Herdr("agents")
        with (patch.object(herdr, "check_target", return_value=True),
              patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane_reader.NoPane("worker")),
              patch.object(client, "run", return_value="fixture% ") as run):
            client.run_in_pane("worker", ["codex", "resume", "thread"], terminal="terminal-one",
                               exit_marker="herdr-exit-0123456789")
        line = cast(str, run.call_args.args[3])
        command, separator, ended = line.rpartition("; (cd / && ")
        self.assertTrue(separator)
        self.assertIn("printf", command)
        hook, redirect = ended.split(" >/dev/null", 1)
        self.assertEqual(redirect, " 2>&1 </dev/null &)")
        words = shlex.split(hook)
        self.assertEqual(Path(words[1]).name, "pane_end.py")
        self.assertEqual(words[2:], ["--session", "agents", "--pane", "worker", "--terminal", "terminal-one"])

    def test_resume_sends_only_a_script_path_and_preserves_the_configuration(self) -> None:
        client = herdr.Herdr("agents")
        snapshot = "model's value\n" * 1000
        command = herdr.AgentLaunchCommand(["env", f"MODELS_LAUNCH_CONFIGURATION={snapshot}",
                                            "printenv", "MODELS_LAUNCH_CONFIGURATION"])
        with (patch.object(herdr, "check_target", return_value=True),
              patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane_reader.NoPane("worker")),
              patch.object(client, "run", return_value="fixture% ") as run):
            client.run_in_pane("worker", command)
        line = cast(str, run.call_args.args[3])
        self.assertNotIn("MODELS_LAUNCH_CONFIGURATION", line)
        source, name = shlex.split(line)
        self.assertEqual(source, ".")
        script = Path(name)
        self.addCleanup(script.unlink, missing_ok=True)
        self.assertEqual(script.stat().st_mode & 0o077, 0)
        _, body = split_scope_preamble(script.read_text().split("\n", 1)[1])
        self.assertEqual(shlex.split(body), command)

    def test_pane_launch_waits_for_shell_cleanup_before_sending_the_command(self) -> None:
        client = herdr.Herdr("agents")
        clock = StartupClock()

        def advance(seconds: float) -> None:
            clock.elapsed += seconds

        def checked(*_args: object, **_kwargs: object) -> bool:
            self.assertFalse(run.called)
            if clock.elapsed < 0.2:
                raise herdr_types.HerdrFailure("pane runs other work: direnv, bash", "wrong_target")
            return clock.elapsed >= 0.4

        with (patch.object(herdr, "check_target", side_effect=checked) as check,
              patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane_reader.NoPane("worker")),
              patch.object(time, "monotonic", lambda: clock.elapsed),
              patch.object(time, "sleep", side_effect=advance),
              patch.object(client, "run", return_value="fixture% ") as run):
            client.run_in_pane("worker", ["claude", "--resume", "thread"])
        self.assertGreaterEqual(check.call_count, 5)
        self.assertGreaterEqual(clock.elapsed, 0.4)
        self.assertEqual([entry.args[1] for entry in run.call_args_list], ["send-keys", "read", "run"])
        run.assert_called_with("pane", "run", "worker", "claude --resume thread")

    def test_all_destinations_start_and_label_before_start(self) -> None:
        run_in_pane = herdr.Herdr.run_in_pane
        program = self.root / "bin" / "codex"
        write_text_atomic(program, f"#!{sys.executable}\nimport os\nprint(os.environ['CODEX_HOME'])\n",
                          new_file_mode=0o700)
        for destination in (herdr.NewTab("workers", "worker"),
                            herdr.SplitPane("parent", "right", 0.3, "worker"),
                            herdr.ExistingPane("worker-pane", "terminal-one")):
            with self.subTest(destination=destination):
                client = Mock(spec=herdr.Herdr)
                cast(Mock, client.read).return_value = "fixture% "
                client.session = "agents"
                cast(Mock, client.result).return_value = {"pane": {"pane_id": "worker-pane"}}
                cast(Mock, client.panes).return_value = [{"pane_id": "worker-pane", "terminal_id": "terminal-one", "session_id": None}]
                cast(Mock, client.pane_activity).return_value = herdr.PaneAtShell()
                cast(Mock, client.startup_processes).return_value = herdr.PaneStartupObservation(herdr.PaneShell(123), herdr.PaneAtShell())
                events: list[str] = []
                def labelled(*_args: object) -> None:
                    events.append("label")
                cast(Mock, client.label_pane).side_effect = labelled
                def process_info(*arguments: str) -> dict[str, object]:
                    if arguments[:2] == ("pane", "process-info"):
                        events.append("process-info")
                        return {"process_info": {"shell_pid": 998044,
                            "foreground_process_group_id": 998044,
                            "foreground_processes": [{"pid": 998044, "name": "zsh", "argv": ["zsh"]}]}}
                    return {"pane": {"pane_id": "worker-pane"}}
                cast(Mock, client.result).side_effect = process_info
                def run_command(pane: str, command: list[str], *, terminal: str = "") -> None:
                    if command[0] == ".":
                        sourced.append(Path(command[1]).read_text(encoding="utf-8"))
                    run_in_pane(cast(herdr.Herdr, client), pane, command, terminal=terminal)
                sourced: list[str] = []
                cast(Mock, client.run_in_pane).side_effect = run_command
                def start(*_args: object, **_kwargs: object) -> herdr.PromptSubmissionNotRequired:
                    events.append("start")
                    _, command = split_scope_preamble(cast(str, cast(Mock, client.run).call_args.args[3]))
                    alias = shlex.quote(f"CODEX_HOME=/wrong {shlex.quote(str(program))}")
                    shell = subprocess.run([shutil.which("zsh") or "/bin/zsh", "-c",
                                            f"alias codex={alias}\n{command}\ncodex\n"],
                                           env={**prepared.env, **fixture_zsh_environment()},
                                           capture_output=True, text=True, check=True)
                    self.assertEqual(shell.stdout.strip(), "/account")
                    return herdr.PromptSubmissionNotRequired()
                prepared = herdr.PreparedAgentEnvironment(Path("/tmp"),
                    {"CODEX_HOME": "/account", "PATH": f"{program.parent}{os.pathsep}{os.defpath}"})
                with (patch.object(herdr, "Herdr", return_value=client),
                      patch.object(herdr, "open_tab", return_value="worker-pane") as opened,
                      patch.object(herdr, "start_agent", side_effect=start) as started,
                      patch.object(client, "pane_row", return_value={"pane_id": "worker-pane",
                          "workspace_id": "workers", "terminal_id": "terminal-one", "session_id": None})):
                    result = herdr.launch_prepared_agent("agents", destination, prepared,
                        "codex", ["resume", "conversation"], herdr.NoOpeningPrompt(), 5000, agent="worker")
                self.assertEqual(result.pane, "worker-pane")
                started.assert_called_once_with("agents", "worker-pane", "codex", ["resume", "conversation"],
                    herdr.NoOpeningPrompt(), 5000, agent="worker")
                if isinstance(destination, herdr.NewTab):
                    opened.assert_called_once_with("agents", "workers", "worker", "/tmp",
                                                   {**prepared.env, "PYTHONPATH": PANE_STARTUP})
                    self.assertEqual(events, ["process-info", "start"])
                else:
                    opened.assert_not_called()
                if isinstance(destination, herdr.SplitPane):
                    self.assertEqual(events, ["label", "process-info", "start"])
                    cast(Mock, client.label_pane).assert_called_once_with("worker-pane", "worker")
                    args = cast(tuple[str, ...], cast(Mock, client.result).call_args_list[0].args)
                    self.assertIn("--no-focus", args)
                    self.assertIn("CODEX_HOME=/account", args)
                if isinstance(destination, herdr.ExistingPane):
                    cast(Mock, client.panes).assert_called_once_with()
                    self.assertEqual(cast(Mock, client.result).call_args_list,
                                     [call("pane", "process-info", "--pane", "worker-pane")])
                    self.assertEqual(events, ["process-info", "start"])
                    self.assertIn("CODEX_HOME=/account", sourced[-1])
                    self.assertIn("cd -- /tmp", sourced[-1])

    def test_existing_pane_clears_the_detached_slice(self) -> None:
        key = process_stop.DETACHED_SLICE_ENV
        for inherited in (True, False):
            with self.subTest(inherited=inherited), patch.dict(os.environ, {"HOME": str(self.root)}, clear=True):
                if inherited:
                    os.environ[key] = "builds-detached-test.slice"
                client = Mock(spec=herdr.Herdr)
                cast(Mock, client.panes).return_value = [{"pane_id": "worker", "terminal_id": "terminal-one"}]
                sourced = capture_sourced(client)
                env = herdr.agent_base_environment({}, frozenset())
                prepared = herdr.PreparedAgentEnvironment(self.root, env)
                with (patch.object(herdr, "Herdr", return_value=client),
                      patch.object(herdr, "start_agent", return_value=herdr.PromptSubmissionNotRequired())):
                    _ = herdr.launch_prepared_agent("agents", herdr.ExistingPane("worker", "terminal-one"),
                        prepared, "codex", [], herdr.NoOpeningPrompt(), 5000, agent="worker")
                self.assertNotIn(f"{key}=", sourced[-1])
                self.assertIn(key, sourced[-1].split(" && export ")[0].split())

    def test_existing_pane_removes_legacy_labels_in_a_private_shell(self) -> None:
        client = Mock(spec=herdr.Herdr)
        cast(Mock, client.panes).return_value = [{"pane_id": "worker", "terminal_id": "terminal-one"}]
        sourced = capture_sourced(client)
        prepared = herdr.PreparedAgentEnvironment(self.root, {
            "CODEX_THREAD_ID": "replacement-native-id", "KEPT_SETTING": "kept"})
        with (patch.object(herdr, "Herdr", return_value=client),
              patch.object(herdr, "start_agent", return_value=herdr.PromptSubmissionNotRequired())):
            _ = herdr.launch_prepared_agent("agents", herdr.ExistingPane("worker", "terminal-one"),
                prepared, "codex", [], herdr.NoOpeningPrompt(), 5000, agent="worker")
        legacy = "SHOWRUNNER_" + "UNIT"
        unit_id = legacy + "_ID"
        shell_environment = {"PATH": os.environ["PATH"], legacy: "old production", unit_id: "old",
                             "SHOWRUNNER_EXTRA": "old value=with spaces", "CODEX_THREAD_ID": "old-native-id"}
        query = (f"; printf '%s\\n' \"${{{legacy}-unset}}\" \"${{{unit_id}-unset}}\" "
                 '"${SHOWRUNNER_EXTRA-unset}" "$CODEX_THREAD_ID" "$KEPT_SETTING"')
        result = subprocess.run([shutil.which("sh") or "/bin/sh", "-c", sourced[-1].rstrip("\n") + query],
                                env=shell_environment, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["unset", "unset", "unset", "replacement-native-id", "kept"])

    def test_existing_pane_refuses_overwriting_proved_foreground_work(self) -> None:
        client = herdr.Herdr("agents")
        log = self.root / "occupied-pane.jsonl"
        clock = StartupClock()

        def transport(*arguments: str, deadline: float = math.inf) -> str:
            del deadline
            with log.open("a") as output:
                _ = output.write(json.dumps(arguments) + "\n")
            if arguments == ("pane", "list"):
                return json.dumps({"result": {"panes": [{"pane_id": "worker", "workspace_id": "workers",
                    "terminal_id": "terminal-one", "agent_session": {"value": None}}]}})
            if arguments == ("pane", "process-info", "--pane", "worker"):
                return json.dumps({"result": {"process_info": {"shell_pid": 998044,
                    "foreground_process_group_id": 998045,
                    "foreground_processes": [{"pid": 998045, "name": "vim", "argv": ["vim"]}]}}})
            return "{}"

        with (patch.object(herdr, "Herdr", return_value=client),
              patch.object(herdr, "time", SimpleNamespace(monotonic=lambda: clock.elapsed, sleep=clock.advance)),
              patch.object(client, "run", side_effect=transport),
              patch.object(herdr, "start_agent") as started,
              self.assertRaises(herdr_types.HerdrFailure)):
            _ = herdr.launch_prepared_agent("agents", herdr.ExistingPane("worker", "terminal-one"),
                herdr.PreparedAgentEnvironment(Path("/tmp"), {}), "codex", [],
                herdr.NoOpeningPrompt(), 5000, agent="worker")
        started.assert_not_called()
        commands = [cast(list[str], json.loads(line)) for line in log.read_text().splitlines()]
        self.assertFalse(any(command[:2] in (["pane", "run"], ["pane", "send-keys"], ["agent", "prompt"])
                             for command in commands))


    def test_existing_failed_agent_exits_without_closing_its_shell(self) -> None:
        client = Mock(spec=herdr.Herdr)
        cast(Mock, client.panes).return_value = [{"pane_id": "worker", "terminal_id": "terminal-one"}]
        cast(Mock, client.pane_activity).return_value = herdr.PaneAtShell()
        cast(Mock, client.startup_processes).return_value = herdr.PaneStartupObservation(
            herdr.PaneShell(123), herdr.PaneAtShell())
        with (patch.object(herdr, "Herdr", return_value=client),
              patch.object(herdr, "start_agent", side_effect=herdr_types.HerdrFailure("start failed"))):
            outcome = herdr.launch_prepared_agent("agents", herdr.ExistingPane("worker", "terminal-one"),
                herdr.PreparedAgentEnvironment(Path("/tmp"), {}), "codex", [],
                herdr.NoOpeningPrompt(), 5000, agent="worker")
        self.assertEqual(outcome, herdr.AgentLaunched("worker", herdr.PromptNotSubmitted("start failed")))
        cast(Mock, client.send_keys).assert_not_called()
        cast(Mock, client.close_pane).assert_not_called()


    def test_existing_shell_exports_account_environment_with_a_staff_row_lock(self) -> None:
        client = Mock(spec=herdr.Herdr)
        cast(Mock, client.panes).return_value = [{"pane_id": "worker", "terminal_id": "terminal-one"}]
        cast(Mock, client.pane_activity).return_value = herdr.PaneAtShell()
        cast(Mock, client.startup_processes).return_value = herdr.PaneStartupObservation(herdr.PaneShell(123), herdr.PaneAtShell())
        lock = "STAFF_ROW_FD_0e8d7a1b-61d3-464c-98df-92de4ec0114c"
        sourced = capture_sourced(client)
        with (patch.dict(os.environ, {lock: "99"}), patch.object(herdr, "Herdr", return_value=client), patch.object(herdr.nix_env, "ensure", return_value=herdr.nix_env.NoEnvrc({"PATH": "/bin", "CLAUDE_CONFIG_DIR": str(self.root / "account"), lock: "99"})), patch.object(herdr, "start_agent", return_value=herdr.PromptSubmissionNotRequired())):
            prepared = herdr.prepare_agent_environment("/tmp", {}, frozenset({"EXCLUDED_TOKEN"}))
            self.assertIsInstance(prepared, herdr.PreparedAgentEnvironment)
            _ = herdr.launch_prepared_agent("agents", herdr.ExistingPane("worker", "terminal-one"),
                cast(herdr.PreparedAgentEnvironment, prepared), "claude", [], herdr.NoOpeningPrompt(), 5000, agent="worker")
        removed = sourced[-1].split("unset ", 1)[1].split(" && export", 1)[0].split()
        self.assertNotIn(lock, removed)
        self.assertNotIn(lock, pane_reader.child_environment({lock: "99"}))
        self.assertIn("EXCLUDED_TOKEN", removed)
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN", removed)
        check = "import os; print(os.environ.get('EXCLUDED_TOKEN', 'absent'), os.environ.get('CLAUDE_CODE_OAUTH_TOKEN', 'absent'), os.environ.get('HERDR_PANE_ID', 'absent'), os.environ.get('CLAUDE_CONFIG_DIR', 'absent'))"
        probe = shlex.join([sys.executable, "-c", check])
        script = "claude() { " + probe + "; }\nalias claude=" + shlex.quote("CLAUDE_CONFIG_DIR=/wrong " + probe) + "\n" + sourced[-1] + "claude\n"
        shell = subprocess.run(["zsh", "-c", script],
            env={**os.environ, "EXCLUDED_TOKEN": "stale", "CLAUDE_CODE_OAUTH_TOKEN": "stale", "HERDR_PANE_ID": "worker"},
            capture_output=True, text=True, check=True)
        self.assertEqual(shell.stdout.strip(), f"absent absent worker {self.root / 'account'}")

    def test_child_environment_omits_no_color(self) -> None:
        child = pane_reader.child_environment({"NO_COLOR": "1", "PATH": "/bin"})
        self.assertNotIn("NO_COLOR", child)
        self.assertEqual(child["PATH"], "/bin")

    def test_agent_exit_or_pid_reuse_before_cleanup_never_signals_the_shell(self) -> None:
        identity = herdr.AgentProcessIdentity(456, 789)
        for fresh in (FileNotFoundError(), herdr.AgentProcessIdentity(456, 999)):
            reader = Mock()
            checked = cast(Mock, reader.identity)
            checked.side_effect = fresh if isinstance(fresh, FileNotFoundError) else None
            checked.return_value = fresh
            with (self.subTest(fresh=fresh), patch.object(os, "kill") as signalled,
                  patch.object(herdr, "_startup_process_reader", return_value=reader)):
                if isinstance(fresh, FileNotFoundError):
                    self.assertFalse(herdr.check_target(identity, action="signal", shell=herdr.PaneShell(123)))
                else:
                    with self.assertRaisesRegex(herdr_types.HerdrFailure, "reused process"):
                        _ = herdr.check_target(identity, action="signal", shell=herdr.PaneShell(123))
            signalled.assert_not_called()
            checked.assert_called_once_with(identity.pid)

    def test_signal_target_check_preserves_the_shell_and_never_sends_a_signal(self) -> None:
        identity = herdr.AgentProcessIdentity(456, 789)
        for case in ("live", "exited", "reused", "shell", "weak"):
            reader = Mock()
            checked = cast(Mock, reader.identity)
            checked.return_value = herdr.AgentProcessIdentity(456, 999) if case == "reused" else identity
            if case == "exited":
                checked.side_effect = FileNotFoundError
            if case == "weak":
                checked.return_value = herdr.AgentProcessIdentity(456, herdr.ProcessGenerationUnavailable("unreadable"))
            with (self.subTest(case=case), patch.object(os, "kill") as signalled,
                  patch.object(herdr, "_startup_process_reader", return_value=reader)):
                agent = herdr.AgentProcessIdentity(123, 789) if case == "shell" else identity
                if case in ("shell", "reused"):
                    message = "agent identity matches the shell" if case == "shell" else "reused process"
                    with self.assertRaisesRegex(herdr_types.HerdrFailure, message):
                        _ = herdr.check_target(agent, action="signal", shell=herdr.PaneShell(123))
                else:
                    self.assertEqual(herdr.check_target(agent, action="signal", shell=herdr.PaneShell(123)), case == "live")
                if case == "shell":
                    checked.assert_not_called()
                else:
                    checked.assert_called_once_with(identity.pid)
                signalled.assert_not_called()


    def test_refused_environment_command_never_starts_an_agent(self) -> None:
        client = herdr.Herdr("agents")
        commands: list[tuple[str, ...]] = []
        clock = StartupClock()

        def run(*arguments: str, deadline: float = math.inf) -> str:
            del deadline
            commands.append(arguments)
            if arguments == ("pane", "process-info", "--pane", "worker"):
                raise herdr_types.HerdrFailure("private process facts are unavailable")
            return "{}"

        with (patch.object(herdr, "Herdr", return_value=client),
              patch.object(herdr, "time", SimpleNamespace(monotonic=lambda: clock.elapsed, sleep=clock.advance)),
              patch.object(client, "panes", return_value=[{
                  "pane_id": "worker", "terminal_id": "terminal-one", "session_id": None}]),
              patch.object(client, "run", side_effect=run),
              patch.object(herdr, "start_agent") as started):
            outcome = herdr.launch_prepared_agent("agents", herdr.ExistingPane("worker", "terminal-one"),
                herdr.PreparedAgentEnvironment(self.root, {}), "codex", [],
                herdr.NoOpeningPrompt(), 5000, agent="worker")
        started.assert_not_called()
        self.assertIsInstance(outcome.outcome, herdr.PromptNotSubmitted)
        self.assertFalse(any(row[:2] == ("pane", "run") for row in commands))


@final
class ConfirmedPaneCloseTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = self.enterContext(isolated_staff_file(root / "staff.json", {}))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HERDR_BIN": str(Path(herdr.__file__).with_name("fake_herdr.py")),
        })))


    def test_finish_restore_keeps_each_record_when_its_close_is_unconfirmed(self) -> None:
        for verified in (False, True):
            with self.subTest(verified=verified), self.retained() as (client, path, original):
                del client
                replacement = pane_launch.read_strict(path)["w1:p2"]
                attempt = pane_launch.resume_attempt(path, "w1:p2")
                outcome = (pane_launch.VerifiedResume(pane_launch.current_launch(replacement, staff.initial_snapshot()),
                                                       frozenset({pane_launch.reference_id(original)}))
                           if verified else pane_launch.FailedResume())
                before = pane_launch.read_strict(path)
                closed: list[str] = []

                def unconfirmed_close(pane: str) -> bool:
                    closed.append(pane)
                    return False

                pane_launch.finish_restore(path, original, attempt, outcome, close=unconfirmed_close)

                self.assertEqual(closed, ["w1:p1" if verified else "w1:p2"])
                self.assertEqual(pane_launch.read_strict(path), before)

        for verified in (False, True):
            with self.subTest(verified=verified, collision=True), self.retained() as (client, path, original):
                del client
                destination = path.with_name("agents.json")
                replacement = original.copy()
                replacement["written_at"] = "2026-11-03T12:00:00Z"
                pane_launch.save(destination, {replacement["pane_id"]: replacement})
                attempt = pane_launch.resume_attempt(destination, replacement["pane_id"])
                panes = {path.stem: [original["pane_id"]], destination.stem: [replacement["pane_id"]]}
                def close_source(pane: str) -> bool:
                    panes[path.stem].remove(pane)
                    return True
                def close_destination(pane: str) -> bool:
                    panes[destination.stem].remove(pane)
                    return True
                outcome = (pane_launch.VerifiedResume(pane_launch.current_launch(replacement, staff.initial_snapshot()),
                                                       frozenset({pane_launch.reference_id(original)}))
                           if verified else pane_launch.FailedResume())
                pane_launch.finish_restore(path, original, attempt, outcome, close=close_destination,
                                           destination=destination, close_source=close_source)
                self.assertEqual(panes, {path.stem: [] if verified else [original["pane_id"]],
                                         destination.stem: [replacement["pane_id"]] if verified else []})
                self.assertEqual(pane_launch.read_strict(destination),
                                 {replacement["pane_id"]: replacement} if verified else {})
                if not verified:
                    self.assertEqual(pane_launch.read_strict(path)[original["pane_id"]], original)

    @contextmanager
    def retained(self) -> Generator[tuple[herdr.Herdr, Path, pane_launch.PaneLaunch]]:
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"HERDR_PANE_RECORD_DIR": folder}):
            path = Path(folder) / "fixture.json"
            entry: pane_launch.PaneLaunch = {
                "pane_id": "w1:p1", "session_id": "conversation", "config_dir": "/account",
                "cwd": "/work", "name": "session-name", "model": "", "remote_control": False,
                "environment": {}, "flags_read": True, "written_at": "2026-11-02T12:00:00Z", "pid": 42,
            }
            pane_launch.save(path, {"w1:p1": entry, "w1:p2": {**entry, "pane_id": "w1:p2"}})
            client = herdr.Herdr("fixture")
            def activity_read(_shell: herdr.PaneShell, _kind: str,
                              _tracked: set[herdr.AgentProcessIdentity]) -> herdr.PaneAtShell | herdr.PaneRunning:
                return client.pane_activity("w1:p1")
            with (patch.object(herdr, "_startup_processes", side_effect=activity_read),
                  patch.object(client, "result", return_value=self.listing()),
                  patch.object(client, "pane_activity", return_value=herdr.PaneAtShell())):
                yield client, path, entry


    def rows(self) -> list[pane_reader.PaneIdentity]:
        return [{"pane_id": pane, "terminal_id": terminal, "workspace_id": "w1", "session_id": None}
                for pane, terminal in (("w1:p1", "term-one"), ("w1:p2", "term-two"))]


    def listing(self) -> dict[str, object]:
        return {"panes": [{**row, "tab_id": "w1:t1"} for row in self.rows()],
                "process_info": {"shell_pid": 998042, "foreground_process_group_id": 998042,
                                 "foreground_processes": [{"pid": 998042, "name": "zsh", "argv": ["zsh"]}]}}


    def test_close_confirms_only_the_target_and_retires_its_launch_once_on_rerun(self) -> None:
        with self.retained() as (client, path, entry):
            rows = self.rows()
            def close(pane: str) -> None:
                rows[:] = [row for row in rows if row["pane_id"] != pane]
            with (patch.object(client, "panes", side_effect=lambda: list(rows)),
                  patch.object(client, "pane_activity", return_value=herdr.PaneAtShell()) as activity,
                  patch.object(client, "_close_pane", side_effect=close) as closed,
                  patch.object(pane_launch, "retire_launch", wraps=pane_launch.retire_launch) as retired):
                _ = client.close_retained_pane("w1:p1", terminal="term-one")
                _ = client.close_retained_pane("w1:p1", terminal="term-one")
            closed.assert_called_once_with("w1:p1")
            activity.assert_called_once_with("w1:p1")
            retired.assert_called_once_with(path, "w1:p1", entry)
            self.assertEqual(list(pane_launch.read_strict(path)), ["w1:p2"])

        for owner in ("removed", "backend unavailable"):
            with self.subTest(owner=owner), self.retained() as (client, path, entry):
                row = staff.StaffRow(staff.StaffId("retired-member"), "unit", "closed-worker", staff.StaffRoot(),
                                    current_session=staff.StaffId("conversation"),
                                    worktree=staff.PresentWorktree("natedev", Path("/work")))
                record = staff.StaffSnapshot(()) if owner == "removed" else staff.StaffSnapshot((row,))
                observed = cast(pane_launch.CurrentLaunch, entry.copy())
                observed["staff_id"] = row.id
                saved = pane_launch.retained_launch(observed, record)
                other = entry.copy()
                other["pane_id"] = "w1:p2"
                pane_launch.save(path, {"w1:p1": saved, "w1:p2": other}, record=record)
                rows = self.rows()[1:]
                with (patch.object(staff, "initial_snapshot", return_value=record),
                      patch.object(client, "result", return_value={"panes": rows}),
                      patch.object(client, "panes", return_value=rows),
                      patch.object(client, "_close_pane") as closed,
                      patch.object(client, "pane_activity") as activity):
                    self.assertTrue(client.close_retained_pane("w1:p1", terminal="term-one"))
                closed.assert_not_called()
                activity.assert_not_called()
                self.assertEqual(list(pane_launch.read_strict(path)), ["w1:p2"])

    def test_close_refuses_a_terminal_that_changes_before_the_close(self) -> None:
        for terminal in ("term-replacement", ""):
            with self.subTest(terminal=terminal), self.retained() as (client, path, entry):
                fresh = self.rows()
                fresh[0]["terminal_id"] = terminal
                with (patch.object(client, "panes", return_value=fresh),
                      patch.object(client, "_close_pane") as closed,
                      redirect_stderr(io.StringIO()) as errors):
                    if terminal:
                        with self.assertRaisesRegex(herdr_types.HerdrFailure, "terminal identity changed"):
                            _ = client.close_retained_pane("w1:p1")
                    else:
                        _ = client.close_retained_pane("w1:p1")
                        self.assertEqual(errors.getvalue().splitlines(), [
                            "herdr conversation: terminal is unknown; target retained"])
                closed.assert_not_called()
                self.assertEqual(pane_launch.read_strict(path)["w1:p1"], entry)


    def test_close_retains_the_launch_when_its_terminal_moves_during_close(self) -> None:
        with self.retained() as (client, path, entry):
            moved = {**self.rows()[0], "pane_id": "w2:p1", "workspace_id": "w2"}
            errors = io.StringIO()
            with (patch.object(client, "panes", side_effect=[self.rows(), [moved, self.rows()[1]]]),
                  patch.object(client, "_close_pane"),
                  redirect_stderr(errors)):
                self.assertFalse(client.close_retained_pane("w1:p1"))
            self.assertEqual(errors.getvalue(), "herdr fixture:w1:p1: closure is pending; record retained\n")
            self.assertEqual(pane_launch.read_strict(path)["w1:p1"], entry)


    def screen_read(self, screen: str) -> Callable[..., str]:
        """Return the styled screen only to a styled read."""
        def read(_pane: str, _lines: int, *, joined: bool, ansi: bool) -> str:
            self.assertTrue(joined)
            return screen if ansi else herdr.plain_screen(screen)
        return read

    @staticmethod
    def stopped_codex_status() -> str:
        # Herdr joined the remaining status text and the zsh prompt in pane p75.
        colors = "\x1b[38;2;255;255;255m\x1b[48;2;65;69;76m"
        return (" \n \n \n\x1b[0m" + colors + " " * 70 + "\x1b[0m\n"
                + "\x1b[0m\x1b[1m" + colors + "›\x1b[0m" + colors + " \x1b[0m"
                + "zsh: terminated  codex --model gpt-6.3-astra -c 'model_reasoning_effort=\"xhigh\"' -c   -C  -c "
                + "\x1b[0m" + colors + " " * 45 + "\x1b[0m\n"
                + "  i1716-cx-producer test_\x1b[0m\x1b[1m\x1b[7m%\x1b[0m" + " " * 44 + "natedev i1716-cx-producer% ")

    def test_empty_shell_close_preserves_work_and_replacement_terminals(self) -> None:
        mark = " " * 96 + "\x1b[1m\x1b[7m%\x1b[0m" + " " * 80
        status = self.stopped_codex_status()
        top, above, last = status.rsplit("\n", 2)
        uncolored = above.replace("\x1b[48;2;65;69;76m", "")
        for case, screen in (("agent", "shell%"), ("program", "shell%"), ("child", "shell%"),
                             ("exec", "shell%"), ("replacement", "shell%"), ("typed", "shell% echo $"),
                             ("wrapped", "natedev worktree% echo " + "x" * 190 + "%"),
                             ("mark and draft", mark + "natedev worktree% echo 50%"),
                             ("draft ends in the prompt", "natedev worktree% echo natedev worktree%"),
                             ("mark and draft ends in the prompt", mark + "natedev worktree% echo natedev worktree%"),
                             ("typed mark", "natedev worktree% echo hello\n% natedev worktree%"),
                             ("pasted mark", "natedev worktree% echo hello\n\x1b[7m%\x1b[0m natedev worktree%"),
                             ("unsent space", mark + "natedev worktree% " + chr(160)),
                             ("status and draft", status + "echo 50%"),
                             ("colored draft", status.replace("  i1716", "\x1b[44m  i1716")),
                             ("color from above", top + "\n" + above + "\x1b[41m\n" + last),
                             ("reverse draft", status.replace("  i1716", "\x1b[7m  i1716")),
                             ("no color above", top + "\n" + uncolored + "\n" + last),
                             ("reverse above", top + "\n" + uncolored.replace("›", "\x1b[7m›") + "\n" + last),
                             ("draft in the box", status.replace(" \x1b[0mzsh:", " x\x1b[0mzsh:").replace("xhigh", "high")),
                             ("draft of two lines", status.replace(" \x1b[0mzsh:", " \n  y\x1b[0mzsh:")),
                             ("no color under the box", top + "\n" + above + "\nzsh: terminated  codex\n" + last),
                             ("unknown color", status.replace("  i1716", "\x1b[38;5;256m  i1716")),
                             ("text before mark", "x" + mark[1:] + "natedev worktree%"),
                             ("arrow", "checkout → echo $"), ("continuation", "more #"),
                             ("quote", "dquote> final #"), ("here document", "heredoc> cost $"),
                             ("multiline", "shell% echo\nmore"), ("unreadable", ""), ("blank", "  ")):
            with self.subTest(case=case), self.retained() as (client, path, entry):
                listing = self.listing()
                if case in ("agent", "program"):
                    listing["process_info"] = {"shell_pid": 998042, "foreground_process_group_id": 123,
                        "foreground_processes": [{"pid": 123, "name": "claude" if case == "agent" else "vim"}]}
                if case == "exec":
                    listing["process_info"] = {"shell_pid": 998042, "foreground_process_group_id": 998042,
                        "foreground_processes": [{"pid": 998042, "name": "ssh", "argv": ["ssh", "host"]}]}
                terminal = "old" if case == "replacement" else "term-one"
                errors = io.StringIO()
                with (patch.object(client, "result", return_value=listing),
                      patch.object(client, "read", side_effect=self.screen_read(screen)) as read,
                      patch.object(client, "_close_pane") as close, redirect_stderr(errors)):
                    if case == "unreadable":
                        read.side_effect = herdr_types.HerdrFailure("screen unavailable")
                    if case == "child":
                        with patch.object(client, "pane_activity", return_value=herdr.PaneRunning(("sleep",))):
                            self.assertFalse(client.close_empty_shell_pane("w1:p1", terminal=terminal))
                    else:
                        self.assertFalse(client.close_empty_shell_pane("w1:p1", terminal=terminal))
                close.assert_not_called()
                self.assertEqual(len(errors.getvalue().splitlines()), 1)
                self.assertEqual(pane_launch.read_strict(path)["w1:p1"], entry)

    def test_empty_prompt_closes_an_idle_shell(self) -> None:
        # Herdr returned these colors for the partial line of a stopped Codex.
        colors = "\x1b[0m\x1b[38;2;16;16;16m\x1b[48;2;240;240;240m"
        mark = colors + " " * 96 + "\x1b[0m\x1b[1m\x1b[7m%\x1b[0m" + " " * 80
        shorter = " " * 60 + "\x1b[1m\x1b[7m%\x1b[0m" + " " * 82
        status = self.stopped_codex_status()
        for prompt in (status, status.replace("  i1716", "\x1b[44m  \x1b[0mi1716"), "%", "natedev .claude%",
                       "mac .claude%", mark + "natedev worktree%", shorter + "natedev worktree%",
                       mark + "natedev " + "long-folder-" * 18 + "%"):
            with self.subTest(prompt=prompt), self.retained() as (client, path, entry):
                listing = self.listing()
                def close(*arguments: str) -> str:
                    self.assertEqual(arguments, ("pane", "close", "w1:p1"))
                    listing["panes"] = []
                    return ""

                with (patch.object(client, "result", return_value=listing),
                      patch.object(client, "read", side_effect=self.screen_read(prompt)),
                      patch.object(client, "run", side_effect=close)):
                    self.assertTrue(client.close_empty_shell_pane("w1:p1", terminal="term-one"))
                self.assertEqual(pane_launch.read_strict(path)["w1:p1"], entry)

    def test_close_refuses_proved_foreground_work_and_keeps_the_launch(self) -> None:
        with self.retained() as (client, path, entry):
            with (patch.object(client, "pane_activity", return_value=herdr.PaneRunning(("editor",))),
                  patch.object(client, "_close_pane") as closed,
                  self.assertRaisesRegex(herdr_types.HerdrFailure, "pane runs other work: editor")):
                _ = client.close_retained_pane("w1:p1")
            closed.assert_not_called()
            self.assertEqual(pane_launch.read_strict(path)["w1:p1"], entry)


    def test_unconfirmed_close_keeps_the_launch_for_a_rerun(self) -> None:
        with self.retained() as (client, path, entry):
            errors = io.StringIO()
            with (patch.object(client, "panes", return_value=self.rows()),
                  patch.object(client, "_close_pane") as closed,
                  redirect_stderr(errors)):
                self.assertFalse(client.close_retained_pane("w1:p1"))
            closed.assert_called_once_with("w1:p1")
            self.assertEqual(errors.getvalue(), "herdr fixture:w1:p1: closure is pending; record retained\n")
            self.assertEqual(pane_launch.read_strict(path)["w1:p1"], entry)


    def test_a_pane_that_stays_open_keeps_its_launch_record(self) -> None:
        with self.retained() as (client, path, entry):
            with (patch.object(client, "panes", return_value=self.rows()),
                  patch.object(client, "run", return_value="{}") as sent):
                _ = client.close_retained_pane("w1:p1", terminal="term-one")
            commands = [cast(tuple[str, ...], event.args) for event in sent.call_args_list]
            self.assertIn(("pane", "close", "w1:p1"), commands)
            self.assertEqual(pane_launch.read_strict(path)["w1:p1"], entry)

    def test_a_terminal_that_moves_during_close_keeps_its_launch_record(self) -> None:
        with self.retained() as (client, path, entry):
            moved = False
            def rows() -> list[pane_reader.PaneIdentity]:
                original = self.rows()
                if moved:
                    original[0] = {**original[0], "pane_id": "w2:p1", "workspace_id": "w2"}
                return original
            def transport(*arguments: str, deadline: float = math.inf) -> str:
                nonlocal moved
                del deadline
                if arguments == ("pane", "close", "w1:p1"):
                    moved = True
                return "{}"
            with (patch.object(client, "panes", side_effect=rows),
                  patch.object(client, "run", side_effect=transport) as sent):
                _ = client.close_retained_pane("w1:p1", terminal="term-one")
            commands = [cast(tuple[str, ...], event.args) for event in sent.call_args_list]
            self.assertIn(("pane", "close", "w1:p1"), commands)
            self.assertEqual(pane_launch.read_strict(path)["w1:p1"], entry)


@final
class PaneSelectionTests(StaffTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HERDR_BIN": str(Path(herdr.__file__).with_name("fake_herdr.py")),
        })))

    def test_stale_or_duplicate_labels_never_select_a_pane(self) -> None:
        row = unit_membership("production", "worker")
        client = herdr.Herdr("fixture")
        panes: list[pane_reader.PaneIdentity] = [
            {"pane_id": "w1:p1", "workspace_id": "w1", "session_id": fixture_runtime_id("another-session"), "label": "stale-label"},
            {"pane_id": "w1:p2", "workspace_id": "w1", "session_id": row.current_session, "label": "stale-label"}]
        with patch.object(client, "panes", return_value=panes):
            self.assertEqual(client.pane_id(row.id), "w1:p2")
            with self.assertRaisesRegex(herdr_types.HerdrFailure, "unavailable or ambiguous"):
                _ = client.pane_id("stale-label")
            panes[1]["session_id"] = fixture_runtime_id("replaced-session")
            with self.assertRaisesRegex(herdr_types.HerdrFailure, "unavailable or ambiguous"):
                _ = client.pane_id(row.id)


@final
class TargetCatastropheTests(StaffTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.client: Mock = Mock(spec=herdr.Herdr)

    @property
    def row(self) -> staff.StaffRow:
        row = next(row for row in staff.initial_snapshot().rows if row.name == "worker")
        return row

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = unit_membership("production", "worker")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"HERDR_PROC": str(self.root / "proc")})))
        foreground_test_support.write_argv(self.root / "proc", 998043, ["claude"])
        cast(Mock, self.client.panes).return_value = [
            {"pane_id": "w1:p1", "terminal_id": "terminal-one", "session_id": self.row.current_session}]
        cast(Mock, self.client.pane_activity).return_value = herdr.PaneRunning(("claude",))
        cast(Mock, self.client.native_session).return_value = self.row.current_session
        cast(Mock, self.client.run).return_value = ""
        visible_screen = herdr.Herdr._visible_screen  # pyright: ignore[reportPrivateUsage]
        def read_visible_screen(pane: str) -> str:
            return visible_screen(cast(herdr.Herdr, self.client), pane)
        self.client.configure_mock(**{"_visible_screen.side_effect": read_visible_screen})
        cast(Mock, self.client.result).return_value = {"process_info": {
            "shell_pid": 998042, "foreground_process_group_id": 998043,
            "foreground_processes": [{"pid": 998043, "name": "claude", "argv": ["claude"]}]}}
        composer = herdr.Herdr.composer
        def read_composer(pane: str) -> herdr.ComposerInput | herdr.NoComposer:
            return composer(cast(herdr.Herdr, self.client), pane)
        cast(Mock, self.client.composer).side_effect = read_composer
        def native(_pid: int, _kind: str) -> pane_reader.NativeAgentProcess:
            identity = cast(str, cast(Mock, self.client.native_session).return_value)
            return pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "private-generation", {})
        _ = self.enterContext(patch.object(pane_reader, "native_process", side_effect=native))
        _ = self.enterContext(patch.object(herdr, "Herdr", return_value=self.client))

    def test_target_check_keeps_the_selected_session_when_the_row_resumes(self) -> None:
        replacement = fixture_runtime_id("resumed-worker")
        _ = staff.update_current_session(self.row.current_session, staff.native_id(replacement))
        cast(Mock, self.client.native_session).return_value = replacement
        for action in ("keys", "close"):
            with self.subTest(action=action):
                with self.assertRaisesRegex(herdr_types.HerdrFailure, f"does not run session {self.row.id}") as refused:
                    _ = herdr.check_target(self.row.id, action=action,
                        place=herdr.HerdrPlace("fixture", "w1:p1"))
                self.assertEqual(refused.exception.code, "wrong_target")
                self.assertTrue(herdr.check_target(replacement, action=action,
                    place=herdr.HerdrPlace("fixture", "w1:p1")))

    def test_target_check_refuses_input_or_closure_of_another_conversation(self) -> None:
        cast(Mock, self.client.native_session).return_value = fixture_runtime_id("another-conversation")
        for action in ("keys", "close"):
            with self.subTest(action=action), self.assertRaisesRegex(herdr_types.HerdrFailure, "does not run session"):
                _ = herdr.check_target(self.row.id, action=action, place=herdr.HerdrPlace("fixture", "w1:p1"))
        cast(Mock, self.client.run).assert_not_called()

    def test_target_check_refuses_signalling_a_reused_pid(self) -> None:
        original = herdr.AgentProcessIdentity(42, 100)
        reader = Mock()
        identity = Mock(return_value=herdr.AgentProcessIdentity(42, 101))
        reader.configure_mock(identity=identity)
        with (patch.object(herdr, "_startup_process_reader", return_value=reader),
              self.assertRaisesRegex(herdr_types.HerdrFailure, "reused process")):
            _ = herdr.check_target(original, action="signal")

    def test_target_check_allows_signalling_the_same_process_generation(self) -> None:
        original = herdr.AgentProcessIdentity(42, 100)
        reader = Mock()
        identity = Mock(return_value=original)
        reader.configure_mock(identity=identity)
        with patch.object(herdr, "_startup_process_reader", return_value=reader):
            self.assertTrue(herdr.check_target(original, action="signal"))
        identity.assert_called_once_with(42)

    def test_target_check_refuses_signalling_the_shell(self) -> None:
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "signal the shell"):
            _ = herdr.check_target(herdr.AgentProcessIdentity(42, 100), action="signal", shell=herdr.PaneShell(42))

    def test_target_check_refuses_closing_another_terminal(self) -> None:
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "another terminal"):
            _ = herdr.check_target(self.row.id, action="close", terminal="replaced-terminal",
                               place=herdr.HerdrPlace("fixture", "w1:p1"))

    def test_target_check_refuses_overwriting_unsaved_input(self) -> None:
        cast(Mock, self.client.run).return_value = "──────────\n❯ keep my draft\n──────────"
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "unsaved input"):
            _ = herdr.check_target(self.row.id, action="keys", text="replacement",
                               place=herdr.HerdrPlace("fixture", "w1:p1"))

    def test_target_check_refuses_closing_a_shell_with_other_live_work(self) -> None:
        cast(Mock, self.client.pane_activity).return_value = herdr.PaneAtShell()
        cast(Mock, self.client.result).return_value = {"process_info": {
            "shell_pid": 42, "foreground_process_group_id": 42,
            "foreground_processes": [{"pid": 42, "name": "bash", "argv": ["bash"]}]}}
        cast(Mock, self.client.startup_processes).return_value = herdr.PaneStartupObservation(
            herdr.PaneShell(42), herdr.PaneAtShell())
        with (patch.object(herdr, "_startup_processes", return_value=herdr.PaneRunning(("editor",))),
              self.assertRaisesRegex(herdr_types.HerdrFailure, "other live work")):
            _ = herdr.check_target(self.row.id, action="close", place=herdr.HerdrPlace("fixture", "w1:p1"))

class HerdrTests(unittest.TestCase):
    def test_move_pane_proof_tracks_the_process_generation(self) -> None:
        first = fixture_runtime_id("move-first-generation")
        second = fixture_runtime_id("move-second-generation")
        pid = 123
        identities: pane_reader.RuntimeIdentities = {}
        with (patch.object(pane_reader, "platform", return_value="linux"),
              patch.object(sessions, "process_start", return_value="first") as started,
              patch.object(pane_reader, "process_environment", return_value={}),
              patch.object(staff, "runtime_id", side_effect=[first, second, second]) as proof):
            with herdr.observe_runtime_identities(identities):
                self.assertEqual(pane_reader.native_process(pid, "claude").current_identity, first)
                self.assertEqual(pane_reader.native_process(pid, "claude").current_identity, first)
                started.return_value = "second"
                self.assertEqual(pane_reader.native_process(pid, "claude").current_identity, second)
                self.assertEqual(pane_reader.native_process(pid, "claude").current_identity, second)
                self.assertEqual(proof.call_args_list, [call(pid), call(pid)])
            self.assertEqual(pane_reader.native_process(pid, "claude").current_identity, second)
        self.assertEqual(proof.call_args_list, [call(pid), call(pid), call(pid)])

    def test_move_pane_socket_timeout_falls_back_to_one_cli_read(self) -> None:
        client = herdr.Herdr("fixture")
        info: dict[str, object] = {"shell_pid": 12, "foreground_process_group_id": 12, "foreground_processes": []}
        limits: list[float] = []

        def socket_timeout(_method: str, **_params: object) -> dict[str, object]:
            limits.append(operation_deadline.remaining())
            raise TimeoutError("fixture socket timeout")

        with (patch.dict(os.environ, {"HERDR_BIN": ""}),
              patch.object(time, "monotonic", return_value=2.0),
              patch.object(client, "socket_request", side_effect=socket_timeout) as request,
              patch.object(client, "run", return_value=json.dumps({"result": {"process_info": info}})) as command,
              herdr.observed_move_panes(pane_reader.MovePaneReads())):
            for _index in range(2):
                self.assertEqual(client.result("pane", "process-info", "--pane", "p1"), {"process_info": info})
        self.assertEqual(limits, [0.5])
        request.assert_called_once_with("pane.process_info", pane_id="p1")
        command.assert_called_once_with("pane", "process-info", "--pane", "p1")

    root: Path = Path()
    fake: Path = Path()
    log: Path = Path()
    responses_path: Path = Path()
    responses: dict[str, CommandResponse | list[CommandResponse]] = {}
    proc: Path = Path()
    process_pane_replies: dict[str, str] = {}
    @property
    def herdr(self) -> herdr.Herdr:
        return herdr.Herdr("fixture")

    @contextmanager
    def prompt_target(self, client: herdr.Herdr, pane: str, session: str, *, read_composer: bool = False
                      ) -> Generator[None]:
        result = client.result
        foreground_test_support.write_argv(pane_reader.proc_root(), 998041, ["claude"])
        def process_info(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
            if arguments[:2] == ("pane", "process-info"):
                return {"process_info": {"shell_pid": 998040, "foreground_process_group_id": 998041,
                    "foreground_processes": [{"pid": 998041, "name": "claude", "argv": ["claude"]}]}}
            return result(*arguments, deadline=deadline)
        def native(pid: int, kind: str) -> pane_reader.NativeAgentProcess:
            if (pid, kind) != (998041, "claude"):
                raise herdr_types.HerdrFailure("unexpected private process")
            return pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(session), "fixture-start", {})
        def composer(_pane: str) -> herdr.ComposerInput:
            return herdr.ComposerInput("")
        with (patch.object(pane_reader.HerdrReader, "panes", return_value=[{"pane_id": pane, "terminal_id": "prompt-terminal", "session_id": session}]),
              patch.object(client, "result", side_effect=process_info),
              nullcontext() if read_composer else patch.object(client, "composer", side_effect=composer),
              patch.object(pane_reader, "native_process", side_effect=native)):
            yield

    @contextmanager
    def question_box(self, client: herdr.Herdr, pane: str, session: str, *, prompt_marker: str = "❯"
                     ) -> Generator[list[tuple[str, ...]]]:
        typed = ""
        commands: list[tuple[str, ...]] = []

        def run(*arguments: str, deadline: float = math.inf) -> str:
            nonlocal typed
            del deadline
            if arguments[:2] == ("pane", "read"):
                self.assertEqual(arguments, ("pane", "read", pane, "--source", "visible", "--format", "ansi"))
                return f"────────────────────\n{prompt_marker} {typed}\n────────────────────"
            commands.append(arguments)
            if arguments[:2] == ("pane", "send-text"):
                typed = arguments[3]
            return ""

        with (self.prompt_target(client, pane, session, read_composer=True),
              patch.object(client, "run", side_effect=run)):
            yield commands

    def test_observed_footer_reads_live_socket_text_and_falls_back_to_the_cli(self) -> None:
        client = self.herdr
        first = "›\n\n  gpt-6.2-astra xhigh"
        updated = "›\n\n  gpt-6.2-sol medium"
        with (patch.dict(os.environ), patch.object(client, "socket_request", side_effect=[
                {"read": {"text": first}}, {"read": {"text": updated}}, OSError("socket unavailable")]) as request,
              patch.object(client, "run", return_value=updated) as cli, herdr.observation_snapshot()):
            _ = os.environ.pop("HERDR_BIN", None)
            self.assertIn("  gpt-6.2-astra xhigh", client.footer("w1:p1", codex=True))
            self.assertIn("  gpt-6.2-sol medium", client.footer("w1:p1", codex=True))
            cli.assert_not_called()
            self.assertIn("  gpt-6.2-sol medium", client.footer("w1:p1", codex=True))
        request.assert_called_with("pane.read", pane_id="w1:p1", source="detection")
        cli.assert_called_once_with("pane", "read", "w1:p1", "--source", "detection")

    def test_report_lists_use_the_socket_and_keep_the_cli_fallback(self) -> None:
        client = self.herdr
        panes = {"panes": [{"pane_id": "w1:p1"}]}
        agents = {"agents": [{"pane_id": "w1:p1", "agent": "codex"}]}
        with (patch.dict(os.environ, {"HERDR_BIN": ""}), herdr.observation_snapshot(),
              patch.object(client, "socket_request", side_effect=[panes, {"agents": None}]) as request,
              patch.object(client, "run", return_value=json.dumps({"result": agents})) as cli):
            for _ in range(2):
                self.assertEqual(client.result("pane", "list"), panes)
                self.assertEqual(client.result("agent", "list"), agents)
        self.assertEqual(request.call_args_list, [call("pane.list"), call("agent.list")])
        cli.assert_called_once_with("agent", "list")

    def test_codex_clone_reads_the_footer_below_a_short_draft(self) -> None:
        from scripts.agents import clone_session
        from scripts.lib import models_registry

        client = self.herdr
        pane, identity = "w1:p1", "clone-source"
        process = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "fixture-start", {})
        launch = herdr.ForegroundLaunch(process, 42, str(self.root), ["codex"])
        source = clone_session.CloneSource(identity, pane, "codex", launch, staff.NotAClone())
        screen = "› A short draft\n\n  gpt-6.2-astra xhigh"
        with (patch.object(client, "run", side_effect=[screen]),
              patch.object(client, "command_terminal", return_value="fixture-terminal"),
              patch.object(client, "native_session", return_value=identity)):
            live = clone_session._live_settings(source, client, self.root)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(live, models_registry.LaunchSettings("codex", "gpt-6.2-astra", "xhigh", ""))

    def test_reverse_transcript_read_starts_at_the_last_complete_record(self) -> None:
        class MeasuredTranscript(io.BytesIO):
            bytes_read: int = 0

            @override
            def read(self, size: int | None = -1) -> bytes:
                block = super().read(size)
                self.bytes_read += len(block)
                return block

        prefix = b"older\n" * 65536
        long_record = b"x" * 150000
        stream = MeasuredTranscript(prefix + long_record + b"\nlatest\nunfinished")
        records = herdr.complete_transcript_lines_from_end(stream)
        self.assertEqual(next(records), b"latest")
        self.assertLess(stream.bytes_read, len(prefix))
        self.assertEqual(next(records), long_record)
        self.assertEqual(next(records), b"older")
        records.close()

    def test_answer_question_checks_the_target_with_the_expected_composer_before_each_key(self) -> None:
        client = self.herdr
        pane, session, text = "w1:p1", "fixture-question", "Use JSON."
        with (self.question_box(client, pane, session) as commands,
              patch.object(herdr, "check_target", wraps=herdr.check_target) as checks):
            client.answer_question(pane, text, target=session)
        self.assertEqual(commands, [("pane", "send-keys", pane, "shift+left"), ("pane", "send-text", pane, text),
                                    ("pane", "send-keys", pane, "enter"), ("pane", "send-keys", pane, "enter")])
        self.assertEqual([cast(str, entry.kwargs["text"]) for entry in checks.call_args_list], ["", text, text])
        self.assertEqual([entry.args for entry in checks.call_args_list], [(session,)] * 3)
        self.assertTrue(all(entry.kwargs["action"] == "keys" for entry in checks.call_args_list))

    def test_answer_question_records_the_text_before_typing(self) -> None:
        from scripts.lib import script_prompts

        client = self.herdr
        pane, session, text = "w1:p1", "fixture-question", "Use JSON."
        record = script_prompts.record
        with self.question_box(client, pane, session) as commands:
            def record_before_send(pane: str, text: str) -> None:
                self.assertNotIn(("pane", "send-text", pane, text), commands)
                record(pane, text)

            with patch.object(script_prompts, "record", side_effect=record_before_send) as evidence:
                client.answer_question(pane, text, target=session)
            evidence.assert_called_once_with(pane, text)
        self.assertIn(("pane", "send-text", pane, text), commands)
        self.assertTrue(script_prompts.typed_by_script(pane, text))

    def test_send_keys_records_printable_text_before_transport(self) -> None:
        from scripts.lib import script_prompts

        client = self.herdr
        pane, session = "w1:p1", "fixture-keys"
        keys = ("y", "e", "s", "enter", "shift+g", "o", "space", "n", "o", "w", "period", "return")

        def send(*arguments: str) -> str:
            self.assertEqual(arguments, ("pane", "send-keys", pane, *keys))
            self.assertTrue(script_prompts.keys_since(pane, before_send))
            self.assertTrue(script_prompts.typed_by_script(pane, "yes"))
            self.assertTrue(script_prompts.typed_by_script(pane, "Go now."))
            return ""

        before_send = datetime.now(timezone.utc) - timedelta(seconds=1)
        with (self.prompt_target(client, pane, session), patch.object(client, "run", side_effect=send) as transport):
            client.send_keys(pane, *keys, target=session)
        transport.assert_called_once()

    def test_send_keys_leaves_no_mark_for_control_keys(self) -> None:
        from scripts.lib import script_prompts

        client = self.herdr
        pane, session = "w1:p1", "fixture-keys"
        before_send = datetime.now(timezone.utc) - timedelta(seconds=1)
        with (self.prompt_target(client, pane, session), patch.object(client, "run", return_value="") as transport):
            client.send_keys(pane, "ctrl-c", "BackSpace", "Enter", target=session)
        transport.assert_called_once_with("pane", "send-keys", pane, "ctrl-c", "BackSpace", "Enter")
        self.assertFalse(script_prompts.keys_since(pane, before_send))

    def test_answer_question_sends_all_keys_with_the_real_codex_box_composer(self) -> None:
        client = self.herdr
        pane, session, text = "w1:p1", "fixture-question", "Use JSON."
        with self.question_box(client, pane, session, prompt_marker="›") as commands:
            client.answer_question(pane, text, target=session)
            self.assertIsInstance(client.composer(pane), herdr.NoComposer)
        self.assertEqual(commands, [("pane", "send-keys", pane, "shift+left"), ("pane", "send-text", pane, text),
                                    ("pane", "send-keys", pane, "enter"), ("pane", "send-keys", pane, "enter")])

    def test_answer_question_rechecks_the_target_before_enter(self) -> None:
        client = self.herdr
        pane, session, text = "w1:p1", "fixture-question", "Use JSON."
        with self.question_box(client, pane, session) as commands:
            def native(_pid: int, _kind: str) -> pane_reader.NativeAgentProcess:
                current = session if len(commands) < 2 else "another-session"
                return pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(current), "fixture-start", {})

            with patch.object(pane_reader, "native_process", side_effect=native):
                with self.assertRaisesRegex(herdr_types.HerdrFailure, "does not run session"):
                    client.answer_question(pane, text, target=session)
        self.assertEqual(commands, [("pane", "send-keys", pane, "shift+left"), ("pane", "send-text", pane, text)])

    def test_failed_source_record_prevents_prompt_submission(self) -> None:
        from scripts.lib import script_prompts

        client = self.herdr
        with (self.prompt_target(client, "w1:p1", "fixture-submission"),
              patch.object(script_prompts, "record", side_effect=OSError("record failed")),
              patch.object(pane_reader.HerdrReader, "run") as submit):
            with self.assertRaisesRegex(OSError, "record failed"):
                client.prompt("w1:p1", "/resume", target="fixture-submission")
        submit.assert_not_called()

    def test_idle_command_checks_the_destination_before_the_final_composer_read(self) -> None:
        client = self.herdr
        pane, terminal, session = "w1:p1", "terminal-1", "fixture-submission"
        text = "/model gpt-6.2-sol --reasoning=high"
        for draft in ("", "typed text", " "):
            screen = f"Earlier output\n  › {draft}\n\n  gpt-6.1-sol medium"
            responses = [screen, ""]
            with (self.subTest(draft=draft),
                  patch.dict(os.environ, {"CONVERSATION_PAUSE_STATE_DIR": str(self.root / "evidence")}),
                  patch.object(client, "readiness",
                               return_value={"agent_status": herdr.AgentStatus.IDLE, "interactive_ready": True}),
                  patch.object(client, "native_session", return_value=session) as native,
                  patch.object(client, "command_terminal", return_value=terminal) as destination,
                  patch.object(client, "run", side_effect=responses) as run):
                transport = Mock()
                transport.attach_mock(native, "conversation")
                transport.attach_mock(destination, "terminal")
                transport.attach_mock(run, "run")
                reads = [call("pane", "read", pane, "--source", "visible", "--format", "ansi")]
                if draft:
                    with self.assertRaisesRegex(herdr_types.HerdrFailure, "^has unsent text$"):
                        client.idle_command(pane, terminal, text, target=session, codex=True)
                    self.assertEqual(run.call_args_list, reads)
                else:
                    client.idle_command(pane, terminal, text, target=session, codex=True)
                    self.assertEqual(run.call_args_list, [*reads, call("agent", "prompt", pane, text)])
                self.assertEqual([step[0] for step in transport.mock_calls],
                                 ["conversation", "terminal", "run"] + ([] if draft else ["run"]))

    def test_idle_command_still_requires_idle_by_default(self) -> None:
        client = self.herdr
        with (patch.object(client, "readiness",
                           return_value={"agent_status": herdr.AgentStatus.WORKING, "interactive_ready": True}),
              patch.object(client, "run") as run):
            with self.assertRaisesRegex(herdr_types.HerdrFailure, "the pane is not idle"):
                client.idle_command("w1:p1", "terminal-1", "/resume", target="fixture-submission", codex=True)
        run.assert_not_called()

    def test_working_claude_command_submits_while_output_scrolls(self) -> None:
        client = self.herdr
        pane, terminal, target = "w1:p1", "terminal-1", "fixture-submission"
        output_rows = 1100

        def read_screen(pane_id: str) -> str:
            nonlocal output_rows
            self.assertEqual(pane_id, pane)
            output_rows += 1
            return f"Output line {output_rows}\n\n────────\n❯ \n────────\n  Opus 5.5 medium\n"

        def pane_rows(*arguments: str) -> dict[str, object]:
            self.assertEqual(arguments, ("pane", "get", pane))
            return {"pane": {"scroll": {"viewport_rows": 6, "max_offset_from_bottom": output_rows,
                                        "offset_from_bottom": 0}}}

        with (patch.dict(os.environ, {"CONVERSATION_PAUSE_STATE_DIR": str(self.root / "evidence")}),
              patch.object(client, "readiness",
                           return_value={"agent_status": herdr.AgentStatus.WORKING, "interactive_ready": True}),
              patch.object(client, "check_command_target") as check_target,
              patch.object(client, "_prompt") as prompt,
              patch.object(client, "result", side_effect=pane_rows) as get,
              patch.object(client, "_visible_screen", side_effect=read_screen) as visible):
            client.idle_command(pane, terminal, "/effort high", target=target, codex=False, allow_working=True)
        self.assertEqual(visible.call_args_list, [call(pane), call(pane)])
        check_target.assert_called_once_with(pane, terminal, target=target, codex=False)
        get.assert_not_called()
        prompt.assert_called_once_with(pane, "/effort high")

    def test_working_command_refuses_a_draft_that_appears_after_the_first_composer_read(self) -> None:
        client = self.herdr
        pane, terminal, session = "w1:p1", "terminal-1", "fixture-submission"
        empty = "Earlier output\n  › \n\n  gpt-6.1-sol medium"
        screen = empty

        def read_composer(_pane: str) -> str:
            nonlocal screen
            observed = screen
            screen = empty.replace("› ", "› typed text")
            return observed

        with (patch.object(client, "readiness",
                           return_value={"agent_status": herdr.AgentStatus.WORKING, "interactive_ready": True}),
              patch.object(client, "read", return_value=empty) as scrollback,
              patch.object(client, "native_session", return_value=session),
              patch.object(client, "command_terminal", return_value=terminal),
              patch.object(client, "_visible_screen", side_effect=read_composer) as visible,
              patch.object(client, "_prompt") as submit):
            with self.assertRaisesRegex(herdr_types.HerdrFailure, "^has unsent text$"):
                client.idle_command(pane, terminal, "/model gpt-6.2-sol --reasoning=high",
                                    target=session, codex=True, allow_working=True)
        self.assertEqual(visible.call_args_list, [call(pane), call(pane)])
        submit.assert_not_called()
        scrollback.assert_not_called()

    def test_socket_request_uses_the_remaining_deadline_for_each_exchange_step(self) -> None:
        now = 100.0
        fragments = iter((b'{"result":', b'{"ok":true}}\n'))

        def connected(address: str) -> None:
            nonlocal now
            self.assertTrue(address.endswith("/herdr.sock"))
            now += 0.125

        def sent(request: bytes) -> None:
            nonlocal now
            self.assertTrue(request.endswith(b"\n"))
            now += 0.125

        def receive(size: int) -> bytes:
            nonlocal now
            self.assertGreater(size, 0)
            now += 0.0625
            return next(fragments)

        set_timeout = Mock()
        stream = SimpleNamespace(connect=connected, sendall=sent, recv=receive, settimeout=set_timeout)
        with (patch.object(time, "monotonic", side_effect=lambda: now), operation_deadline.within(100.5),
              patch("socket.socket", return_value=nullcontext(stream))):
            self.assertEqual(pane_reader.session_socket_request("fixture", "pane.process_info"), {"ok": True})
        self.assertEqual(set_timeout.call_args_list, [call(0.5), call(0.375), call(0.25), call(0.1875)])

    def test_working_command_refuses_a_conversation_that_changes_during_the_first_composer_read(self) -> None:
        client = self.herdr
        pane, terminal, session = "w1:p1", "terminal-1", "fixture-submission"
        text = "/model gpt-6.2-sol --reasoning=high"
        screen = "Earlier output\n  › \n\n  gpt-6.1-sol medium"
        conversation = session

        def read_composer(pane_id: str) -> str:
            nonlocal conversation
            self.assertEqual(pane_id, pane)
            conversation = "replacement"
            return screen

        def read_conversation(_pane: str, _kind: str, _timeout: float) -> str:
            return conversation

        with (patch.dict(os.environ, {"CONVERSATION_PAUSE_STATE_DIR": str(self.root / "evidence")}),
              patch.object(client, "readiness",
                           return_value={"agent_status": herdr.AgentStatus.WORKING, "interactive_ready": True}),
              patch.object(client, "native_session", side_effect=read_conversation),
              patch.object(client, "command_terminal", return_value=terminal),
              patch.object(client, "_visible_screen", side_effect=read_composer) as visible,
              patch.object(client, "run", return_value=screen) as run):
            with self.assertRaisesRegex(herdr_types.HerdrFailure, "the conversation changed"):
                client.idle_command(pane, terminal, text, target=session, codex=True, allow_working=True)
        visible.assert_called_once_with(pane)
        run.assert_not_called()

    def test_timed_out_prose_keeps_its_source_in_the_delayed_hook(self) -> None:
        from scripts.hooks import conversation_pause
        from scripts.lib import script_prompts

        for error in (subprocess.TimeoutExpired("herdr", 10),
                      herdr_types.HerdrFailure("input can still arrive", "agent_prompt_stalled")):
            client = self.herdr
            with (self.subTest(error=type(error).__name__),
                  self.prompt_target(client, "w1:p1", "fixture-submission"),
                  patch.dict(os.environ, {"CONVERSATION_PAUSE_STATE_DIR": str(self.root / "evidence")}),
                  patch.object(pane_reader.HerdrReader, "run", side_effect=error) as submit):
                with self.assertRaises(type(error)):
                    client.prompt("w1:p1", "Continue", target="fixture-submission")
                text = cast(str, submit.call_args.args[-1])
                self.assertTrue(text.startswith('<system-reminder source="script">'))
                self.assertFalse(script_prompts.typed_by_script("w1:p1", text))
                with patch.object(script_prompts, "typed_here", side_effect=AssertionError("store read")):
                    source = conversation_pause.prompt_source(text, lambda: frozenset(), lambda: (),
                                                              typed_by_script=script_prompts.typed_here)
                self.assertIs(source, conversation_pause.PromptSource.SCHEDULED)

    def test_enveloped_prompt_keeps_plain_text_evidence_at_the_record_limit(self) -> None:
        from scripts.lib import script_prompts

        client = self.herdr
        pane, session = "w1:p1", "fixture-submission"
        configuration = Path(os.environ["CONF_DIR"])
        _ = write_config_fixture(configuration / "script_prompts.conf", "# whole: 1..\nmax_records=1\n")
        script_prompts.record(pane, "yes")
        with (self.prompt_target(client, pane, session),
              patch.object(client, "run", return_value="") as transport):
            client.prompt(pane, "Continue", target=session)
        text = script_prompt("Continue")
        transport.assert_called_once_with("agent", "prompt", pane, text)
        self.assertFalse(script_prompts.typed_by_script(pane, text))
        self.assertTrue(script_prompts.typed_by_script(pane, "yes"))

    def test_timed_out_slash_command_keeps_its_source_record(self) -> None:
        from scripts.lib import script_prompts

        for error in (subprocess.TimeoutExpired("herdr", 10),
                      herdr_types.HerdrFailure("input can still arrive", "agent_prompt_stalled")):
            client = self.herdr
            with (self.subTest(error=type(error).__name__),
                  self.prompt_target(client, "w1:p1", "fixture-submission"),
                  patch.dict(os.environ, {"CONVERSATION_PAUSE_STATE_DIR": str(self.root / "evidence")}),
                  patch.object(pane_reader.HerdrReader, "run", side_effect=error)):
                with self.assertRaises(type(error)):
                    client.prompt("w1:p1", "/resume", target="fixture-submission")
                self.assertTrue(script_prompts.typed_by_script("w1:p1", "/resume"))

    @override
    def setUp(self) -> None:
        _ = import_module("scripts.whoami.agent_accounts")
        _ = cast(object, self.enterContext(patch.object(pane_reader, "_PLATFORM", "linux")))
        # Server start mechanics do not depend on the name. The one-session rule has its own tests.
        # These fixtures specify process startup and argv; PromptSubmissionTests
        # exercises the real transcript/readiness path without this substitute.
        def submitted(client: herdr.Herdr, pane: str, opening: herdr.OpeningPrompt,
                      _launched_at: datetime, _timeout_ms: int) -> herdr.PromptSubmitOutcome:
            session = (opening.transcript.session_id if isinstance(opening.transcript, herdr.SessionTranscript)
                       else "fixture-submission")
            with self.prompt_target(client, pane, session):
                client.prompt(pane, opening.text, target=session)
            return herdr.PromptSubmitted(datetime.now(timezone.utc))
        _ = self.enterContext(patch.object(herdr.Herdr, "submit_opening_prompt", submitted))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        # Load account readers before a test selects a different platform.
        _ = import_module("scripts.whoami.agent_accounts")
        self.fake = self.root / "fake-herdr"
        source = Path(__file__).with_name("fake_herdr.py").read_text()
        _ = self.fake.write_text("#!" + sys.executable + "\n" + source.split("\n", 1)[1])
        self.fake.chmod(0o755)
        self.log = self.root / "log"
        self.responses_path = self.root / "responses.json"
        self.responses = {"default": {"stdout": "", "code": 0}}
        self.process_pane_replies = {}
        self.proc = self.root / "proc"
        self.proc.mkdir()
        (self.root / "home/.claude/sessions").mkdir(parents=True)
        configuration = self.root / "fixture-config"
        environment = config_environment(configuration)
        _ = write_config_fixture(configuration / "codex_daemon.conf", "agents_slice=app-agents.slice\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            **environment,
            "HERDR_BIN": str(self.fake), "SYSTEMD_RUN": str(self.fake), "SYSTEMCTL": str(self.fake),
            "HERDR_PROC": str(self.proc), "FAKE_HERDR_LOG": str(self.log),
            "FAKE_HERDR_RESPONSES": str(self.responses_path), "PATH": str(self.root / "no-tools"),
            "HOME": str(self.root / "home"), "XDG_CONFIG_HOME": str(self.root / "config"),
        }, clear=True)))
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        self.configure([], "")
        self.configure_herdr(["workspace", "list"], json.dumps({"result": {"workspaces": []}}))
        if not process_boundary_for_case(self):
            real_run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

            def fixture_command(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
                if command[0] != str(self.fake):
                    return real_run(command, **options)
                return self.run_fake(command, cast(float, options.get("timeout", pane_reader.PROGRAM_TIMEOUT_SECONDS)),
                                     environment=cast(dict[str, str] | None, options.get("env")))

            _ = self.enterContext(patch.object(subprocess, "run", fixture_command))

    def test_agent_status_decodes_all_server_states_and_future_states_as_unknown(self) -> None:
        for raw, state in [(value.value, value) for value in herdr.AgentStatus] + [("future-state", herdr.AgentStatus.UNKNOWN)]:
            with self.subTest(raw=raw):
                self.configure_herdr(["agent", "list"], json.dumps({"result": {"agents": [
                    {"pane_id": "worker", "agent": "codex", "agent_status": raw}]}}))
                self.configure_herdr(["agent", "get", "worker"], json.dumps({"result": {"agent": {
                    "agent_status": raw}}}))
                self.assertIs(self.herdr.agents()[0]["agent_status"], state)
                self.assertIs(self.herdr.readiness("worker")["agent_status"], state)
                self.configure_herdr(["pane", "read", "worker", "--source", "visible", "--format", "ansi"],
                                     "────────\n❯ \n────────")
                observation = self.herdr.prompt_input_state("worker")
                self.assertEqual(isinstance(observation, herdr.PromptInputReady),
                                 state in {herdr.AgentStatus.WORKING, herdr.AgentStatus.IDLE, herdr.AgentStatus.DONE})
                if isinstance(observation, herdr.PromptInputReady):
                    self.assertEqual(observation.idle, state in {herdr.AgentStatus.IDLE, herdr.AgentStatus.DONE})

    def test_agent_inventory_decodes_a_reported_session_id(self) -> None:
        identity = fixture_runtime_id("agent-inventory-report")
        self.configure_herdr(["agent", "list"], json.dumps({"result": {"agents": [{
            "pane_id": "worker", "agent": "codex", "agent_status": "idle",
            "agent_session": {"kind": "id", "value": identity},
        }]}}))
        self.assertEqual(self.herdr.agents()[0]["agent_session"], herdr.ReportedAgentSession(identity))

    def test_agent_inventory_decodes_no_reported_session(self) -> None:
        reports: list[dict[str, object]] = [{}, {"agent_session": {"kind": "pending"}}]
        for report in reports:
            with self.subTest(report=report):
                self.configure_herdr(["agent", "list"], json.dumps({"result": {"agents": [{
                    "pane_id": "worker", "agent": "codex", "agent_status": "idle", **report,
                }]}}))
                self.assertEqual(self.herdr.agents()[0]["agent_session"], herdr.NoReportedAgentSession())

    def test_agent_inventory_rejects_a_malformed_session_report(self) -> None:
        reports: list[object] = [None, "thread", [], {}, {"kind": 7}, {"kind": "id"},
                                 {"kind": "id", "value": 7}]
        for report in reports:
            with self.subTest(report=report):
                self.configure_herdr(["agent", "list"], json.dumps({"result": {"agents": [{
                    "pane_id": "worker", "agent": "codex", "agent_status": "idle", "agent_session": report,
                }]}}))
                with self.assertRaisesRegex(herdr_types.HerdrFailure, "herdr agent session"):
                    _ = self.herdr.agents()

    @process_boundary
    def test_label_pane_uses_a_persistent_pane_label(self) -> None:
        self.herdr.label_pane("worker", "dispatch-owner")
        self.assertEqual(self.commands()[-1], ["--session", "fixture", "pane", "rename", "worker", "dispatch-owner"])

    def test_one_codex_foreground_process_uses_its_session_report_without_a_rollout(self) -> None:
        current = fixture_runtime_id("reported-current")
        row = staff.StaffRow(staff.native_id(fixture_runtime_id("reported-fixed")), "producer", "probe",
                             staff.StaffRoot(), current_session=staff.native_id(current))
        membership = staff.StaffSnapshot((row,))
        pane = {"pane_id": "w1:p1", "workspace_id": "w1", "terminal_id": "report-terminal",
                "agent_session": {"value": current}}
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [pane]}}))
        self.configure_herdr(["pane", "process-info", "--pane", "w1:p1"], json.dumps({"result": {"process_info": {
            "shell_pid": 998070, "foreground_process_group_id": 998075,
            "foreground_processes": [{"pid": 998075, "argv": ["codex", "--no-daemon"]}]}}}))
        fake_unit_host.process(os.environ, 998075, 998070, ["codex", "--no-daemon"], {})
        (self.proc / "998075/fd").mkdir()
        with fake_unit_host.private_process_registry():
            parsed = self.herdr.panes()
            scan = self.herdr.scan_row_panes(membership, [dict(entry) for entry in parsed])
            self.assertEqual(scan.found[row.id][0]["pane_id"], "w1:p1")
            self.assertEqual(self.herdr.native_session("w1:p1", "codex", 1), current)
            self.herdr.prompt("w1:p1", "Read the next task.", target=current)
        self.assertIn("Read the next task.", self.commands()[-1][-1])

    def test_stale_report_cannot_claim_a_shell_a_claude_pane_or_two_foreground_processes(self) -> None:
        current = fixture_runtime_id("stale-pane-report")
        row = staff.StaffRow(staff.native_id(fixture_runtime_id("stale-fixed")), "producer", "probe",
                             staff.StaffRoot(), current_session=staff.native_id(current))
        membership = staff.StaffSnapshot((row,))
        pane: dict[str, object] = {"pane_id": "w1:p1", "workspace_id": "w1", "agent_session": {"value": current}}
        for arguments in ((["zsh"],), (["claude"],), (["codex"], ["zsh"])):
            with self.subTest(arguments=arguments):
                foreground: list[dict[str, object]] = []
                for offset, argv in enumerate(arguments):
                    pid = 998075 + offset
                    fake_unit_host.process(os.environ, pid, 998070, argv, {})
                    (self.proc / str(pid) / "fd").mkdir(exist_ok=True)
                    foreground.append({"pid": pid, "argv": argv})
                self.configure_herdr(["pane", "process-info", "--pane", "w1:p1"], json.dumps({"result": {
                    "process_info": {"shell_pid": 998070, "foreground_process_group_id": 998075,
                                     "foreground_processes": foreground}}}))
                with fake_unit_host.private_process_registry(), redirect_stderr(io.StringIO()):
                    scan = self.herdr.scan_row_panes(membership, [pane])
                self.assertEqual(scan.found, {})
                if arguments in ((["zsh"],), (["claude"],)):
                    with self.assertRaisesRegex(herdr_types.HerdrFailure,
                                                "^expected one foreground codex process, found 0$"):
                        _ = self.herdr.native_session("w1:p1", "codex", 1, pane_row=pane)

    def test_ambiguous_codex_foreground_reports_only_program_names(self) -> None:
        current = fixture_runtime_id("uncertain-foreground")
        row = staff.StaffRow(staff.native_id(fixture_runtime_id("uncertain-fixed")), "producer", "probe",
                             staff.StaffRoot(), current_session=staff.native_id(current))
        pane: dict[str, object] = {"pane_id": "w1:p1", "workspace_id": "w1", "tab_id": "w1:t1",
                                   "agent_session": {"value": current}}
        command = ["codex", "resume", current]
        leader, other, shell = 998075, 998076, 998070
        fake_unit_host.process(os.environ, leader, shell, command, {})
        leader_status = self.proc / str(leader) / "status"
        (leader_status.parent / "exe").symlink_to(self.fake)
        private_command = ["codex", "private-argument"]
        cases = (
            ("separate Codex process", "codex", leader, other, private_command, self.fake, True, False),
            ("unrelated foreground process", "git", shell, other, ["git", "private-argument"], self.fake, True, False),
            ("Codex thread", "tokio-rt-worker", shell, leader, private_command, self.fake, True, True),
            ("unverified Codex leader", "tokio-rt-worker", shell, leader, private_command, self.fake, False, False),
            ("forked child before exec", "tokio-rt-worker", leader, other, command, self.fake, True, True),
            ("unrelated Codex leaders", "tokio-rt-worker", shell, other, command, self.fake, True, False),
            ("child with a different executable", "tokio-rt-worker", leader, other, command,
             self.responses_path, True, False),
        )
        for case, name, parent, group, args, executable, leader_verified, owner_proved in cases:
            with self.subTest(case=case):
                fake_unit_host.process(os.environ, other, parent, args, {})
                child_exe = self.proc / str(other) / "exe"
                child_exe.unlink(missing_ok=True)
                child_exe.symlink_to(executable)
                if leader_verified:
                    _ = leader_status.write_text(f"Tgid:\t{leader}\n")
                else:
                    leader_status.unlink()
                _ = (self.proc / str(other) / "status").write_text(f"Tgid:\t{group}\n")
                task = self.proc / str(leader) / "task" / str(other)
                if group == leader:
                    task.mkdir(exist_ok=True)
                    _ = (task / "status").write_text(f"Tgid:\t{group}\n")
                foreground = [{"pid": leader, "name": "codex", "argv": command},
                              {"pid": other, "name": name, "argv": args}]
                if group == leader:
                    foreground.reverse()
                info: dict[str, object] = {
                    "shell_pid": shell, "foreground_process_group_id": leader, "foreground_processes": foreground}
                self.configure_herdr(["pane", "process-info", "--pane", "w1:p1"], json.dumps({
                    "result": {"process_info": info}}))
                with fake_unit_host.private_process_registry(), redirect_stderr(io.StringIO()) as errors:
                    scan = self.herdr.scan_row_panes(staff.StaffSnapshot((row,)), [pane])
                if owner_proved:
                    self.assertEqual(scan.found[row.id], [pane])
                    descendants = (pane_reader.CodexForegroundDescendant(other, name, False),) if group == other else ()
                    self.assertEqual(pane_reader.foreground_pane_owner(info), pane_reader.ProvedCodexForeground(
                        leader, command, None, descendants))
                    continue
                self.assertEqual(scan.found, {})
                self.assertEqual(len(scan.unknown), 1)
                programs = f"{name}, codex" if group == leader else f"codex, {name}"
                self.assertIn(f"Foreground programs are {programs}", errors.getvalue())
                if name != "git" and group == other:
                    self.assertIn("expected one foreground codex process, found 2", errors.getvalue())
                self.assertNotIn("private-argument", errors.getvalue())
                self.assertNotIn(current, errors.getvalue())

    def test_a_codex_fork_that_changes_after_the_pane_report_is_read_again(self) -> None:
        current = fixture_runtime_id("forked-child-changes")
        command = ["codex", "resume", current]
        leader, other, shell = 998075, 998076, 998070
        reported: list[dict[str, object]] = [{"pid": leader, "name": "codex", "argv": command},
                    {"pid": other, "name": "tokio-rt-worker", "argv": command}]
        git: dict[str, object] = {"pid": other, "name": "git", "argv": ["git", "status"]}
        cases: tuple[tuple[str, str, list[dict[str, object]] | None,
                           tuple[pane_reader.CodexForegroundDescendant, ...], bool], ...] = (
            ("fork ran exec", "exec", [reported[0], git],
             (pane_reader.CodexForegroundDescendant(other, "git", False),), True),
            ("fork exited", "gone", [reported[0]], (), True),
            ("fork is a zombie", "zombie", None,
             (pane_reader.CodexForegroundDescendant(other, "tokio-rt-worker", True),), False),
        )
        for case, change, fresh, descendants, read_again in cases:
            with self.subTest(case=case):
                shutil.rmtree(self.proc)
                self.proc.mkdir()
                fake_unit_host.process(os.environ, leader, shell, command, {})
                (self.proc / str(leader) / "exe").symlink_to(self.fake)
                _ = (self.proc / str(leader) / "status").write_text(f"Tgid:\t{leader}\n")
                fake_unit_host.process(os.environ, other, leader, command, {})
                child = self.proc / str(other)
                (child / "exe").symlink_to(self.fake)
                _ = (child / "status").write_text(f"Tgid:\t{other}\n")
                if change == "zombie":
                    stat = child / "stat"
                    _ = stat.write_text(stat.read_text().replace(" S ", " Z ", 1))
                reads: list[int] = []
                read_bytes = Path.read_bytes

                def read_process_file(path: Path) -> bytes:
                    raw = read_bytes(path)
                    if path == child / "cmdline" and raw.startswith(b"codex\0"):
                        if change == "exec":
                            _ = path.write_bytes(b"git\0status\0")
                        elif change == "gone":
                            (child / "stat").unlink(missing_ok=True)
                    return raw

                def again(processes: list[dict[str, object]] | None = fresh) -> dict[str, object]:
                    reads.append(1)
                    return {"shell_pid": shell, "foreground_process_group_id": leader,
                            "foreground_processes": processes or []}

                info = pane_reader.PaneProcessInfoRead(
                    {"shell_pid": shell, "foreground_process_group_id": leader, "foreground_processes": reported},
                    again)
                with (patch.object(pane_reader, "_PLATFORM", "linux"), patch.object(Path, "read_bytes", read_process_file)):
                    self.assertEqual(pane_reader.foreground_pane_owner(info),
                                     pane_reader.ProvedCodexForeground(leader, command, None, descendants))
                self.assertEqual(len(reads), 1 if read_again else 0)

    def test_pane_report_and_resume_accept_an_empty_or_matching_identity(self) -> None:
        current = fixture_runtime_id("herdr-codex-launch")
        other = fixture_runtime_id("stale-report-loser")

        def configure(report: str, info: dict[str, object]) -> tuple[staff.StaffSnapshot, dict[str, object]]:
            rows = tuple(staff.StaffRow(staff.native_id(fixture_runtime_id("fixed-" + value)), "producer", name,
                                       staff.StaffRoot(), current_session=staff.native_id(value))
                         for name, value in (("native", current), ("reported", other)))
            pane: dict[str, object] = {"pane_id": "w1:p1", "workspace_id": "w1", "terminal_id": "terminal",
                                       "agent_session": {"value": report}}
            self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [pane]}}))
            process_info = pane_reader.json_object(info["process_info"], "fixture process info")
            process_info.update(shell_pid=998069, foreground_process_group_id=998070)
            self.configure_herdr(["pane", "process-info", "--pane", "w1:p1"], json.dumps({"result": info}))
            return staff.StaffSnapshot(rows), pane

        for source, report in (("pane", current), ("resume", other), ("resume", ""), ("resume", current)):
            with self.subTest(source=source, report=report):
                with tempfile.TemporaryDirectory(dir=self.root) as folder:
                    argv = ["codex", "resume", current] if source == "resume" else ["codex", "--no-daemon"]
                    with codex_launch_evidence(Path(folder), argv) as info:
                        membership, pane = configure(report, info)
                        with redirect_stderr(io.StringIO()):
                            scan = self.herdr.scan_row_panes(membership, [pane])
                        if report in ("", current):
                            self.assertEqual(scan.found[membership.rows[0].id], [pane])
                        else:
                            self.assertEqual(scan.found, {})
                            with patch.object(self.herdr, "pane_row", return_value={"pane_id": "w1:p1",
                                              "workspace_id": "w1", "terminal_id": "terminal", "session_id": report}):
                                with self.assertRaises(herdr_types.HerdrFailure):
                                    self.herdr.prompt("w1:p1", "Do not send this task.", target=current)
                            self.assertEqual([command for command in self.commands()
                                              if command[2:4] == ["agent", "prompt"]], [])

    def test_unknown_pane_warning_uses_fixed_staff_id_and_keeps_all_evidence(self) -> None:
        client = self.herdr
        owner = staff.StaffRow(staff.native_id(fixture_runtime_id("scanned-owner")), "producer", "current-name",
                              staff.StaffRoot(), current_session=staff.native_id(fixture_runtime_id("scanned-session")))
        other = staff.native_id(fixture_runtime_id("other-owner"))
        pane: dict[str, object] = {"pane_id": "w1:p1", "tab_id": "w1:t1", "label": "old-name"}
        reason = "fixture unreadable process"
        expected = herdr.RowPaneScan({}, [herdr.UnknownPane("w1:p1", "w1:t1", reason)])
        notice = f"herdr fixture:w1:p1 tab w1:t1: pane evidence is unknown: {reason}; row placement retained\n"
        directory = self.root / "warning-records"
        for member, printed in ((other, False), (owner.id, True), ("", True)):
            with (self.subTest(member=member),
                  patch.dict(os.environ, {"HERDR_PANE_RECORD_DIR": str(directory)}),
                  patch.object(client, "result", side_effect=herdr_types.HerdrFailure(reason)),
                  redirect_stderr(io.StringIO()) as errors):
                entry: dict[str, object] = {"session_id": "fixture-session", "written_at": "fixture-time", "environment": {}}
                if member:
                    del entry["session_id"]
                    entry["staff_id"] = member
                write_text_atomic(directory / "fixture.json", json.dumps({"w1:p1": entry}))
                scan = client.scan_row_panes(staff.StaffSnapshot((owner,)), [pane])
            self.assertEqual(scan, expected)
            self.assertEqual(errors.getvalue(), notice if printed else "")

    def test_pane_that_starts_or_exits_keeps_placement_without_a_notice(self) -> None:
        client = self.herdr
        owner = staff.StaffRow(staff.native_id(fixture_runtime_id("changing-owner")), "unit", "changing",
                              staff.StaffRoot(), current_session=staff.native_id(fixture_runtime_id("changing-session")))
        pane: dict[str, object] = {"pane_id": "w1:p1", "tab_id": "w1:t1"}
        registry = self.root / "changing-sessions"
        registry.mkdir()
        unavailable = "pid 992001: native registry identity is unavailable"
        for agent, case, births, record, notice in (
                ("claude", "exits during the check",
                 ["birth", pane_reader.NativeRegistryChanging(pane_reader.process_exit_reason(992001))], True, ""),
                ("claude", "PID was reused", ["birth", "new birth"], False, ""),
                ("claude", "exits before the read", [pane_reader.NativeRegistryChanging(pane_reader.process_exit_reason(992001))], True, ""),
                ("codex", "exits before the read", [pane_reader.NativeRegistryChanging(pane_reader.process_exit_reason(992001))], False, ""),
                ("claude", "steady", ["birth", "birth"], True,
                 f"herdr fixture:w1:p1 tab w1:t1: pane evidence is unknown: {unavailable}; row placement retained\n")):
            info = {"process_info": {"shell_pid": 992000, "foreground_process_group_id": 992001,
                                    "foreground_processes": [{"pid": 992001, "argv": [agent]}]}}
            foreground_test_support.write_reply_argv(self.proc, info)
            with (self.subTest(agent=agent, case=case),
                  patch.dict(os.environ, {"NOTIFIER_SESSIONS_DIR": str(registry)}),
                  patch.object(client, "result", return_value=info),
                  patch.object(pane_reader, "_process_birth", side_effect=births),
                  patch.object(pane_reader, "process_environment", return_value={}),
                  patch.object(staff, "runtime_id", return_value=""),
                  redirect_stderr(io.StringIO()) as errors):
                (registry / "992001.json").unlink(missing_ok=True)
                if record:
                    _ = (registry / "992001.json").write_text("{}")
                scan = client.scan_row_panes(staff.StaffSnapshot((owner,)), [pane])
            reason = unavailable if notice else "starting or exiting"
            self.assertEqual(scan, herdr.RowPaneScan({}, [
                herdr.UnknownPane("w1:p1", "w1:t1", reason, changing=not notice)]))
            self.assertEqual(errors.getvalue(), notice)

    def test_layout_scan_warns_when_a_live_claude_registry_record_stays_missing(self) -> None:
        configuration = self.root / "configuration"
        _ = write_config_fixture(configuration / "shutdown.conf", "start_seconds=20\n")
        registry = self.root / "missing-sessions"
        registry.mkdir()
        pid = 992001
        ticks = os.sysconf("SC_CLK_TCK")
        fake_unit_host.process(os.environ, pid, 992000, ["claude"], {}, started=str(100 * ticks))
        info = {"process_info": {"shell_pid": 992000, "foreground_process_group_id": pid,
                                "foreground_processes": [{"pid": pid, "argv": ["claude"]}]}}
        pane: dict[str, object] = {"pane_id": "w1:p1", "tab_id": "w1:t1"}
        client = self.herdr
        with (patch.dict(os.environ, {**config_environment(configuration), "NOTIFIER_SESSIONS_DIR": str(registry)}),
              patch.object(client, "result", return_value=info),
              patch.object(pane_reader, "_process_birth", return_value=str(100 * ticks)),
              patch.object(staff, "runtime_id", return_value=""),
              herdr.pane_evidence_run(), redirect_stderr(io.StringIO()) as errors):
            _ = (self.proc / "uptime").write_text("119.0 0.0\n")
            self.assertEqual(client.scan_row_panes(staff.StaffSnapshot(()), [pane]).unknown,
                             [herdr.UnknownPane("w1:p1", "w1:t1", "starting", starting=True)])
            self.assertEqual(errors.getvalue(), "")
            _ = (self.proc / "uptime").write_text("120.0 0.0\n")
            scan = client.scan_row_panes(staff.StaffSnapshot(()), [pane])
        reason = f"pid {pid}: native registry identity is unavailable"
        self.assertEqual(scan.unknown, [herdr.UnknownPane("w1:p1", "w1:t1", reason)])
        self.assertIn(reason, errors.getvalue())

    def test_mac_layout_scan_warns_after_the_worker_start_limit_if_ps_cannot_read_argv(self) -> None:
        configuration = self.root / "configuration"
        _ = write_config_fixture(configuration / "shutdown.conf", "start_seconds=20\n")
        _ = write_config_fixture(configuration / "direct.conf", "pane_agent_start_seconds=90\n")
        pid = 992001
        client = self.herdr
        pane: dict[str, object] = {"pane_id": "p2", "tab_id": "t1", "terminal_id": "terminal-2"}
        reply = {"process_info": {"shell_pid": 992000, "foreground_process_group_id": pid,
                                 "foreground_processes": [{"pid": pid, "argv": ["claude"]}]}}
        info = DARWIN_BSD_INFO()
        info.pbi_pgid = pid
        info.pbi_start_tvsec = 100

        def run(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            if argv[1:] == ["-o", "lstart=,tty=", "-p", str(pid)]:
                return subprocess.CompletedProcess(argv, 0, NATIVE_PROCESS_START + " ttys001\n", "")
            self.assertEqual(argv[1:], ["-o", "command=", "-p", str(pid)])
            return subprocess.CompletedProcess(argv, 0, "(claude)\n", "")

        with (patch.dict(os.environ, {**config_environment(configuration), "HERDR_PLATFORM": "darwin",
                                     "HERDR_PANE_RECORD_DIR": str(self.root / "launch-records")}),
              patch.object(pane_reader, "darwin_process_bsd_info", return_value=info),
              patch.object(pane_reader, "run_program", side_effect=run),
              patch.object(client, "result", return_value=reply),
              patch.object(time, "time", return_value=100) as clock,
              herdr._record_worker_start(client.session, "terminal-2", "claude", 90_000),  # pyright: ignore[reportPrivateUsage]
              herdr.pane_evidence_run(), redirect_stderr(io.StringIO()) as errors):
            record = staff.StaffSnapshot(())
            clock.return_value = 130
            scan = client.scan_row_panes(record, [pane])
            self.assertEqual(scan, herdr.RowPaneScan({}, [herdr.UnknownPane("p2", "t1", "starting", starting=True)]))
            self.assertEqual(errors.getvalue(), "")
            clock.return_value = 190
            scan = client.scan_row_panes(record, [pane])
        reason = f"process {pid}: arguments are unreadable"
        self.assertEqual(scan, herdr.RowPaneScan({}, [herdr.UnknownPane("p2", "t1", reason)]))
        self.assertIn(reason, errors.getvalue())

    def test_process_birth_names_an_exited_process_as_changing(self) -> None:
        for case, present, expected in (("exited", False, pane_reader.NativeRegistryChanging),
                                        ("unreadable", True, ValueError)):
            with (self.subTest(case=case), patch.dict(os.environ, {"HERDR_PLATFORM": "linux"}),
                  patch.object(sessions, "process_start", return_value=None),
                  patch.object(Path, "exists", autospec=True, return_value=present) as exists,
                  self.assertRaises(ValueError) as raised):
                _ = pane_reader._process_birth(992001)  # pyright: ignore[reportPrivateUsage]
            self.assertIs(type(raised.exception), expected)
            exists.assert_called_once_with(Path("/proc/992001"))

    def test_unreadable_pane_session_reports_one_anomaly_and_keeps_the_pane(self) -> None:
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [{
            "pane_id": "w1:p1", "workspace_id": "w1", "terminal_id": "terminal", "agent_session": {"value": 7}}]}}))
        with redirect_stderr(io.StringIO()) as errors:
            panes = self.herdr.panes()
        self.assertEqual([(pane["pane_id"], pane["session_id"]) for pane in panes], [("w1:p1", None)])
        self.assertEqual(errors.getvalue().splitlines(), ["herdr: pane session is unreadable"])

    def test_unmarked_child_cannot_inherit_its_directors_staff_identity(self) -> None:
        with patch.dict(os.environ, {"STAFF_ID": "s123456789ab", ('' + 'SHOWRUNNER_' + 'UNIT'): "old",
                                     ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "alpha", "KEPT_SETTING": "kept"}):
            environment = pane_reader.unmarked_environment()
        self.assertNotIn("STAFF_ID", environment)
        self.assertNotIn(('' + 'SHOWRUNNER_' + 'UNIT'), environment)
        self.assertNotIn(('' + 'SHOWRUNNER_' + 'UNIT_ID'), environment)
        self.assertEqual(environment["KEPT_SETTING"], "kept")


    def configure(self, arguments: list[str], stdout: str = "", code: int = 0, stderr: str = "") -> None:
        if arguments[2:4] == ["pane", "process-info"] and stdout and code == 0:
            try:
                result = pane_reader.decode_object(stdout, "fixture reply").get("result")
            except herdr_types.HerdrFailure:
                result = None
            if isinstance(result, dict):
                foreground_test_support.write_reply_argv(self.proc, cast(dict[str, object], result), only_missing=True)
        self.responses[" ".join(arguments)] = {"stdout": stdout, "code": code, "stderr": stderr}
        _ = self.responses_path.write_text(json.dumps(self.responses))

    def commands(self) -> list[list[str]]:
        return [cast(list[str], json.loads(line)) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def server_creation(self, session: str = "fixture", *, scopes: bool = True) -> list[str]:
        """The transient server unit's systemd-run argv; with pane scopes, the server's SHELL is the wrapper."""
        shell = [f"--setenv=SHELL={self.root}/home/.local/state/herdr/pane-shell",
                 "--setenv=HERDR_PANE_SHELL=/bin/sh"] if scopes else []
        return ["--user", f"--unit=herdr-{session}.service", "--collect", "-p", "CPUWeight=1000", "-p", "MemoryLow=1G",
                "-p", "MemorySwapMax=0", *shell, str(self.fake), "--session", session, "server"]

    def start_commands(self) -> list[list[str]]:
        """Startup commands, excluding read-only lifecycle observations."""
        return [command for command in self.commands()
                if command[2:4] not in (["agent", "get"], ["pane", "process-info"])]

    def configure_herdr(self, arguments: list[str], stdout: str = "", code: int = 0, stderr: str = "") -> None:
        self.configure(["--session", "fixture", *arguments], stdout, code, stderr)

    def configure_startup_shell(self, pane: str) -> None:
        """Supply private shell facts for the shared target check."""
        if "--session fixture pane list" not in self.responses:
            self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
                {"pane_id": pane, "terminal_id": "terminal-one", "workspace_id": "w1"}]}}))
        if not (self.proc / "10").exists():
            self.startup_process(10, ["zsh"])
        self.configure_herdr(["pane", "process-info", "--pane", pane], self.startup_observation(["zsh"]))

    def configure_claude_start(self, pane: str, *names: str) -> None:
        self.configure_startup_shell(pane)
        not_found = json.dumps({"error": {"code": "agent_not_found", "message": "agent is absent"}})
        for name in names:
            self.configure_herdr(["agent", "get", name], code=1, stderr=not_found)
        self.configure_herdr(["agent", "get", pane], json.dumps({"result": {"agent": {
            "terminal_id": "terminal-one", "agent": "claude", "agent_status": "idle"}}}))
        self.configure_herdr(["pane", "read", pane, "--source", "visible", "--format", "ansi"], "───────\n❯ \n───────")

    def claude_start_invocations(self, pane: str) -> list[list[str]]:
        invocations = [shlex.split(command[5].split("; then", 1)[0])[1:] for command in self.commands()
                       if command[2:5] == ["pane", "run", pane] and command[5].startswith("if ")]
        for invocation in invocations:
            self.assertEqual(invocation[3], "--trust-error")
            self.assertFalse(Path(invocation[4]).parent.exists())
            del invocation[3:5]
        return invocations

    def configure_tab_start(self, pane: str, label: str, session_id: str) -> list[str]:
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
            {"pane_id": pane, "label": label}]}}))
        return ["agent", "start", label, "--kind", "claude", "--pane", pane,
                "--", "--session-id", session_id]

    def process(self, pid: int, parent: int, arguments: list[str], environment: dict[str, str]) -> Path:
        process = self.proc / str(pid)
        process.mkdir(exist_ok=True)
        _ = process.joinpath("stat").write_text(f"{pid} (fixture with ) parenthesis) S {parent} " + "0 " * 17 + "1\n")
        _ = process.joinpath("cmdline").write_bytes("\0".join([*arguments, ""]).encode())
        _ = process.joinpath("environ").write_bytes("\0".join([*(f"{key}={value}" for key, value in environment.items()), ""]).encode())
        process.joinpath("cwd").symlink_to(self.root)
        for session in list(self.process_pane_replies):
            self.configure_process_panes(session)
        return process

    def configure_process_panes(self, session: str) -> None:
        """Give unchanged fake processes corresponding live panes, unless a test sets its own reply."""
        key = f"--session {session} pane list"
        response = self.responses.get(key)
        if response is not None and response != {"stdout": self.process_pane_replies.get(session), "code": 0, "stderr": ""}:
            return
        ids = {entry.split("=", 1)[1] for process in self.proc.iterdir() if process.name.isdecimal()
               for entry in (process / "environ").read_text().split("\0") if entry.startswith("HERDR_PANE_ID=")}
        text = json.dumps({"result": {"panes": [
            {"pane_id": pane, "workspace_id": pane.split(":")[0]} for pane in sorted(ids)]}})
        self.process_pane_replies[session] = text
        self.configure(["--session", session, "pane", "list"], text)

    def unix_socket(self, path: Path, inode: int, *, listening: bool = True) -> None:
        table = self.proc / "net" / "unix"
        table.parent.mkdir(exist_ok=True)
        flags = "00010000" if listening else "00000000"
        if not table.exists():
            _ = table.write_text("Num RefCount Protocol Flags Type St Inode Path\n")
        with table.open("a") as output:
            _ = output.write(f"0000000000000000: 00000002 00000000 {flags} 0001 01 {inode} {path}\n")
        if listening:
            session = "default" if path.parent.name == "herdr" else path.parent.name
            self.configure_process_panes(session)

    def socket_fd(self, process: Path, inode: int, *, fd: int = 3) -> None:
        directory = process / "fd"
        directory.mkdir(exist_ok=True)
        directory.joinpath(str(fd)).symlink_to(f"socket:[{inode}]")

    def darwin(self) -> None:
        _ = cast(object, self.enterContext(patch.object(pane_reader, "_PLATFORM", "darwin")))
        _ = cast(object, self.enterContext(patch.object(sys, "platform", "darwin")))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HERDR_PS": str(self.fake), "HERDR_LSOF": str(self.fake), "LAUNCHCTL": str(self.fake),
            "SHUTDOWN_OPEN": str(self.fake),
        })))

        self.configure(["managername"], "Aqua\n")

    def darwin_environment(self, pid: int, command: str, environment: str) -> None:
        self.configure(["-o", "command=", "-p", str(pid)], command + "\n")
        self.configure(["eww", "-o", "command=", "-p", str(pid)], command + " " + environment + "\n")

    def darwin_sockets(self, text: str) -> None:
        self.configure(["-n", "-P", "-a", "-U", "-u", str(os.getuid()), "-F", "pfn"], text)

    def darwin_process_table(self, text: str, *, terminals: Mapping[int, str] | None = None) -> None:
        executables: list[str] = []
        terminals_and_executables: list[str] = []
        commands: list[str] = []
        for line in text.splitlines():
            pid, parent, uid, command = line.split(maxsplit=3)
            executables.append(f"{pid} {parent} {uid} {command.split()[0]}")
            terminal = "??" if terminals is None else terminals.get(int(pid), "??")
            terminals_and_executables.append(f"{pid} {parent} {uid} {terminal} {command.split()[0]}")
            commands.append(f"{pid} {command}")
        self.configure(["-U", str(os.getuid()), "-o", "pid=,ppid=,uid=,comm="], "\n".join(executables))
        self.configure(["-U", str(os.getuid()), "-o", "pid=,ppid=,uid=,tdev=,comm="],
                       "\n".join(terminals_and_executables))
        self.configure(["-U", str(os.getuid()), "-o", "pid=,command="], "\n".join(commands))

    def darwin_startup_table(self, text: str, *, started: str = "Tue Nov  3 08:00:00 2026") -> None:
        """Supply process facts without an environment or a proc tree."""
        self.darwin_process_table(text)
        states: list[str] = []
        generations: list[herdr.AgentProcessIdentity] = []
        microseconds = int(datetime.strptime(started, "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc).timestamp()) * 1_000_000 + 123456
        for line in text.splitlines():
            pid, parent, _uid, _command = line.split(maxsplit=3)
            states.append(f"{pid} {parent} S {started}")
            generations.append(herdr.AgentProcessIdentity(int(pid), microseconds))
        _ = self.enterContext(native_process_commands(11, generations=tuple(generations)))
        self.configure(["-axo", "pid=,ppid=,state=,lstart="], "\n".join(states))
        self.configure(["-o", "tpgid=", "-p", "10"], "10\n")

    def darwin_startup_pane(self, arguments: list[str]) -> None:
        """Use the existing Mac command fake and reject unexpected process reads."""
        self.darwin()
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"HERDR_PROC": str(self.root / "missing-proc")})))
        self.responses["default"] = {"stdout": "", "code": 1, "stderr": "unexpected process query"}
        self.configure_herdr(["pane", "process-info", "--pane", "pane-1"], self.startup_observation(arguments))

    def test_darwin_startup_at_shell_needs_no_proc_or_environment(self) -> None:
        self.darwin_startup_pane(["zsh"])
        self.darwin_startup_table(f"10 1 {os.getuid()} /bin/zsh\n")
        self.assertEqual(self.herdr.startup_processes("pane-1", "claude", 1),
                         herdr.PaneStartupObservation(herdr.PaneShell(10), herdr.PaneAtShell()))
        self.assertEqual(STARTUP_PROCESSES(herdr.PaneShell(10), "claude", set()), herdr.PaneAtShell())
        self.assertFalse(any("eww" in command for command in self.commands()))

    def test_darwin_startup_reports_foreground_work(self) -> None:
        self.darwin_startup_pane(["/usr/bin/vim", "plan.md"])
        self.darwin_startup_table(f"10 1 {os.getuid()} /bin/zsh\n11 10 {os.getuid()} /usr/bin/vim plan.md\n")
        self.configure(["-o", "tpgid=", "-p", "10"], "11\n")
        self.assertEqual(self.herdr.startup_processes("pane-1", "claude", 1).activity,
                         herdr.PaneRunning(("/usr/bin/vim",)))
        self.assertEqual(STARTUP_PROCESSES(herdr.PaneShell(10), "claude", set()),
                         herdr.PaneRunning(("/usr/bin/vim",)))

    def test_darwin_startup_identifies_native_and_node_agents_under_the_shell(self) -> None:
        self.darwin_startup_pane(["zsh"])
        for kind, arguments in (("claude", ["/opt/bin/claude", "--resume", "thread"]),
                                ("codex", ["/opt/bin/codex", "resume", "thread"]),
                                ("claude", ["/opt/bin/node", "/opt/lib/@anthropic-ai/claude-code/cli.js"]),
                                ("codex", ["/opt/bin/node", "/opt/lib/@openai/codex/bin/codex.js"])):
            with self.subTest(kind=kind, arguments=arguments):
                self.configure_herdr(["pane", "process-info", "--pane", "pane-1"], self.startup_observation(arguments))
                self.darwin_startup_table(f"10 1 {os.getuid()} /bin/zsh\n11 10 {os.getuid()} {shlex.join(arguments)}\n")
                tracked: set[herdr.AgentProcessIdentity] = set()
                activity = STARTUP_PROCESSES(herdr.PaneShell(10), kind, tracked)
                self.assertIsInstance(activity, herdr.AgentProcessPresent)
                assert isinstance(activity, herdr.AgentProcessPresent)
                self.assertEqual(len(activity.identities), 1)
                identity = activity.identities[0]
                self.assertEqual(identity.pid, 11)
                self.assertIsInstance(identity.start_ticks, int)
                assert isinstance(identity.start_ticks, int)
                self.assertGreater(identity.start_ticks, 0)
                self.assertEqual(tracked, {identity})
        self.assertFalse(any("eww" in command for command in self.commands()))

    def test_darwin_startup_retains_exec_and_parent_changes_but_drops_reused_pids(self) -> None:
        self.darwin_startup_pane(["zsh"])
        shell = f"10 1 {os.getuid()} /bin/zsh\n"
        self.darwin_startup_table(shell + f"11 10 {os.getuid()} /opt/bin/claude\n")
        tracked: set[herdr.AgentProcessIdentity] = set()
        first = STARTUP_PROCESSES(herdr.PaneShell(10), "claude", tracked)
        self.assertIsInstance(first, herdr.AgentProcessPresent)
        assert isinstance(first, herdr.AgentProcessPresent)
        self.assertEqual({identity.pid for identity in first.identities}, {11})
        self.darwin_startup_table(shell + f"11 1 {os.getuid()} /opt/bin/runtime\n")
        self.assertEqual(STARTUP_PROCESSES(herdr.PaneShell(10), "claude", tracked), first)
        self.darwin_startup_table(shell + f"11 1 {os.getuid()} /opt/bin/runtime\n",
                                  started="Tue Nov  3 08:00:01 2026")
        self.assertEqual(STARTUP_PROCESSES(herdr.PaneShell(10), "claude", tracked), herdr.PaneAtShell())
        self.assertEqual(tracked, set())

    def test_darwin_startup_discards_a_process_that_exits_during_the_walk(self) -> None:
        self.darwin_startup_pane(["zsh"])
        shell = f"10 1 {os.getuid()} /bin/zsh\n"
        self.darwin_startup_table(shell + "11 10 0 /usr/bin/sudo\n")
        self.darwin_process_table(shell)
        self.configure(["-o", "command=", "-p", "11"], code=1)
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual(STARTUP_PROCESSES(herdr.PaneShell(10), "claude", set()), herdr.PaneAtShell())
        self.assertIn(["-o", "command=", "-p", "11"], self.commands())

    def test_darwin_startup_keeps_a_child_from_the_same_process_snapshot(self) -> None:
        self.darwin_startup_pane(["zsh"])
        self.darwin_startup_table(f"10 1 {os.getuid()} /bin/zsh\n11 10 {os.getuid()} /opt/bin/claude\n")
        # Earlier process tables cannot describe a child that starts later.
        self.configure(["-axo", "pid=,state=,lstart="], "10 S Tue Nov  3 08:00:00 2026\n")
        self.configure(["-axo", "pid=,ppid="], "10 1\n11 10\n")
        tracked: set[herdr.AgentProcessIdentity] = set()
        activity = STARTUP_PROCESSES(herdr.PaneShell(10), "claude", tracked)
        self.assertIsInstance(activity, herdr.AgentProcessPresent)
        assert isinstance(activity, herdr.AgentProcessPresent)
        self.assertEqual({identity.pid for identity in activity.identities}, {11})
        self.assertEqual(self.commands().count(["-axo", "pid=,ppid=,state=,lstart="]), 1)
        self.assertNotIn(["-axo", "pid=,ppid="], self.commands())

    def test_darwin_startup_reports_another_users_foreground_command(self) -> None:
        self.darwin_startup_pane(["zsh"])
        shell = f"10 1 {os.getuid()} /bin/zsh\n"
        self.darwin_startup_table(shell + "11 10 0 /usr/bin/sudo /usr/bin/vim plan.md\n")
        self.darwin_process_table(shell)
        self.configure(["-o", "command=", "-p", "11"], "/usr/bin/sudo /usr/bin/vim plan.md\n")
        self.configure(["-o", "tpgid=", "-p", "10"], "11\n")
        self.assertEqual(STARTUP_PROCESSES(herdr.PaneShell(10), "claude", set()),
                         herdr.PaneRunning(("/usr/bin/sudo",)))
        self.assertIn(["-o", "command=", "-p", "11"], self.commands())

    def test_darwin_startup_passes_the_callers_timeout_to_each_process_read(self) -> None:
        self.darwin_startup_pane(["claude"])
        shell = f"10 1 {os.getuid()} /bin/zsh\n"
        self.darwin_startup_table(shell + f"11 10 {os.getuid()} /opt/bin/claude\n12 10 0 /usr/bin/sudo\n")
        self.darwin_process_table(shell + f"11 10 {os.getuid()} /opt/bin/claude\n")
        self.configure(["-o", "command=", "-p", "12"], "/usr/bin/sudo /usr/bin/vim plan.md\n")
        run_program = pane_reader.run_program
        timeouts: list[float] = []

        def read(argv: list[str], timeout: float = 10.0, *,
                 environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            if argv[1:3] != ["--session", "fixture"]:
                timeouts.append(timeout)
            return run_program(argv, timeout=timeout, environment=environment)

        timer = SimpleNamespace(monotonic=lambda: 0.0)
        with (patch.object(herdr, "time", timer),
              patch.object(pane_reader, "time", timer),
              patch.object(pane_reader, "run_program", read)):
            reader = STARTUP_PROCESS_READER(0.75)
            self.assertEqual(reader.arguments(11), ["/opt/bin/claude"])
            self.assertEqual(reader.arguments(12), ["/usr/bin/sudo", "/usr/bin/vim", "plan.md"])
            self.assertEqual(reader.foreground(10), 10)
        self.assertEqual(timeouts, [0.75] * 5)

    def test_darwin_startup_reads_no_process_snapshot_without_an_agent_pid(self) -> None:
        self.darwin_startup_pane(["zsh"])
        self.assertEqual(self.herdr.startup_processes("pane-1", "claude", 1).activity, herdr.PaneAtShell())
        reply = self.startup_observation(["claude"]).replace('"pid": 11, ', "")
        self.configure_herdr(["pane", "process-info", "--pane", "pane-1"], reply)
        self.assertEqual(self.herdr.startup_processes("pane-1", "claude", 1).activity,
                         herdr.AgentProcessPresent(()))
        self.assertEqual(self.commands(), [["--session", "fixture", "pane", "process-info", "--pane", "pane-1"]] * 2)

    def test_darwin_startup_reports_a_deadline_stopped_read_as_unreadable(self) -> None:
        self.darwin_startup_pane(["zsh"])
        self.darwin_startup_table(f"10 1 {os.getuid()} /bin/zsh\n11 10 {os.getuid()} /usr/bin/vim\n")
        clock = StartupClock()
        reads: list[tuple[float, float]] = []

        def read(argv: list[str], timeout: float = 10.0, *,
                 environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            reads.append((clock.elapsed, timeout))
            clock.elapsed += min(0.1, timeout)
            if timeout <= 0.1:
                raise subprocess.TimeoutExpired(argv, timeout)
            return self.run_fake(argv, timeout, environment=environment)

        timer = SimpleNamespace(monotonic=lambda: clock.elapsed)
        with (patch.object(herdr, "time", timer),
              patch.object(pane_reader, "time", timer),
              patch.object(pane_reader, "run_program", read)):
            activity = STARTUP_PROCESSES(herdr.PaneShell(10), "claude", set(), timeout=0.25)
        self.assertEqual(activity, herdr.PaneProcessesUnreadable())
        self.assertEqual(len(reads), 3)
        self.assertTrue(all(0 < timeout <= 0.25 - called_at for called_at, timeout in reads), reads)
        self.assertAlmostEqual(clock.elapsed, 0.25)


    def test_darwin_cleanup_does_not_signal_a_pid_reused_between_generation_reads(self) -> None:
        self.darwin_startup_pane(["claude"])
        self.darwin_startup_table(f"10 1 {os.getuid()} /bin/zsh\n11 10 {os.getuid()} /opt/bin/claude\n")
        original = herdr.AgentProcessIdentity(11, NATIVE_PROCESS_MICROSECONDS)
        replacement = herdr.AgentProcessIdentity(11, NATIVE_PROCESS_MICROSECONDS + 1)
        with (native_process_commands(11, generations=(original, replacement)),
              patch.object(os, "kill") as signalled):
            self.assertTrue(herdr.check_target(original, action="signal", shell=herdr.PaneShell(10)))
            with self.assertRaisesRegex(herdr_types.HerdrFailure, "reused process"):
                _ = herdr.check_target(original, action="signal", shell=herdr.PaneShell(10))
        signalled.assert_not_called()


    def test_linux_startup_keeps_children_read_before_a_missing_thread_list_but_not_after(self) -> None:
        self.startup_process(10, ["zsh"])
        self.startup_process(11, ["claude"])
        tasks = self.proc / "10" / "task"
        first = tasks / "1"
        _ = (tasks / "10").rename(first)
        second = tasks / "2"
        second.mkdir()
        (first / "children").unlink()
        iterdir = Path.iterdir

        def threads(path: Path) -> Generator[Path]:
            if path == tasks:
                yield from order
            else:
                yield from iterdir(path)

        for child_thread in (first, second):
            child_list = child_thread / "children"
            _ = child_list.write_text("11")
            expected = (herdr.AgentProcessPresent((herdr.AgentProcessIdentity(11, 1100),))
                        if child_thread == first else herdr.PaneProcessesUnreadable())
            for order in ([first, second], [second, first]):
                with self.subTest(child_thread=child_thread.name, threads=order), patch.object(Path, "iterdir", threads):
                    self.assertEqual(STARTUP_PROCESSES(herdr.PaneShell(10), "claude", set()), expected)
            child_list.unlink()

    def test_darwin_startup_reports_failed_ps_as_unreadable(self) -> None:
        self.darwin_startup_pane(["/usr/bin/vim", "plan.md"])
        for query in (["-axo", "pid=,ppid=,state=,lstart="],
                      ["-U", str(os.getuid()), "-o", "pid=,ppid=,uid=,comm="],
                      ["-U", str(os.getuid()), "-o", "pid=,command="],
                      ["-o", "tpgid=", "-p", "10"]):
            with self.subTest(query=query):
                self.darwin_startup_table(f"10 1 {os.getuid()} /bin/zsh\n11 10 {os.getuid()} /usr/bin/vim plan.md\n")
                self.configure(query, code=1, stderr="process table denied")
                self.assertEqual(STARTUP_PROCESSES(herdr.PaneShell(10), "claude", set()),
                                 herdr.PaneProcessesUnreadable())

    def run_fake(self, argv: list[str], timeout: float = 10.0, *,
                 environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        """Replay the command fake in process while Popen models the server child."""
        self.assertGreater(timeout, 0)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, environment if environment is not None else dict(os.environ), clear=True), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = fake_herdr.main(argv[1:])
        return subprocess.CompletedProcess(argv, code, stdout.getvalue(), stderr.getvalue())

    def detached_server(self) -> tuple[Mock, Mock]:
        self.darwin()
        _ = self.enterContext(patch.object(herdr, "security_session", return_value=herdr.DesktopSession()))
        _ = self.enterContext(patch.object(pane_reader, "run_program", side_effect=self.run_fake))
        poll = Mock(return_value=None)
        child = SimpleNamespace(pid=42, poll=poll, wait=Mock(return_value=0))
        _ = self.enterContext(patch.object(os, "killpg"))
        self.darwin_sockets(f"p42\nf3\nn{self.root}/config/herdr/sessions/fixture/herdr.sock\n")
        spawn = self.enterContext(patch.object(subprocess, "Popen", return_value=child))
        return spawn, poll

    def test_security_session_distinguishes_aqua_background_and_failed_queries(self) -> None:
        self.darwin()
        for answer, code, expected in (("Aqua\n", 0, herdr.DesktopSession),
                                       ("Background\n", 0, herdr.NonDesktopSession),
                                       ("", 1, herdr.SessionKindUnreadable)):
            with self.subTest(answer=answer, code=code):
                self.configure(["managername"], answer, code, "manager unavailable" if code else "")
                self.assertIsInstance(herdr.security_session(), expected)
        self.assertEqual(self.commands(), [["managername"]] * 3)

    def test_non_desktop_restore_opens_attach_before_waiting_for_its_listener(self) -> None:
        self.darwin()
        status = "--session fixture status server"
        sockets = f"-n -P -a -U -u {os.getuid()} -F pfn"
        self.responses[status] = [{"stdout": "status: stopped\n", "code": 0}, {"stdout": "status: stopped\n", "code": 0},
                                  {"stdout": "status: running\n", "code": 0}]
        self.responses[sockets] = [{"stdout": "", "code": 0}]
        _ = self.responses_path.write_text(json.dumps(self.responses))
        clock = StartupClock()
        def advance(seconds: float) -> None:
            clock.elapsed += seconds
        with patch.object(herdr, "time", SimpleNamespace(monotonic=lambda: clock.elapsed, sleep=advance)):
            owned = herdr.restore_server("fixture", 2000, session_kind=herdr.NonDesktopSession())
        self.assertEqual(owned, herdr.WindowServerCreated())
        calls = self.commands()
        opener = ["-na", "/Applications/Nix Apps/Ghostty.app", "--args", "-e", str(self.fake),
                  "session", "attach", "fixture"]
        self.assertEqual(calls[2], opener)
        self.assertEqual(calls[3:5], [["--session", "fixture", "status", "server"]] * 2)
        self.assertFalse(any(row[2:] == ["server"] or row[2:4] == ["workspace", "close"] for row in calls))

    def test_linux_client_discovery_in_an_isolated_copy_does_not_need_darwin_launcher(self) -> None:
        _ = self.process(42, 1, ["herdr", "session", "attach", "fixture"], {})
        isolated = self.root / "isolated/scripts/herdr"
        isolated.mkdir(parents=True)
        _ = shutil.copy2(Path(herdr.__file__), isolated / "herdr.py")
        _ = shutil.copy2(Path(pane_reader.__file__), isolated / "pane_reader.py")
        _ = shutil.copy2(Path(herdr.__file__).with_name("place.py"), isolated / "place.py")
        _ = shutil.copy2(Path(herdr.__file__).with_name("herdr_types.py"), isolated / "herdr_types.py")
        _ = shutil.copy2(Path(herdr.__file__).with_name("pane_launch.py"), isolated / "pane_launch.py")
        _ = shutil.copy2(Path(herdr.__file__).with_name("pane_starts.py"), isolated / "pane_starts.py")
        _ = shutil.copy2(Path(herdr.__file__).with_name("pane_env.py"), isolated / "pane_env.py")
        _ = shutil.copy2(Path(herdr.__file__).with_name("launch_records.py"), isolated / "launch_records.py")
        _ = shutil.copy2(Path(herdr.__file__).with_name("message_proof.py"), isolated / "message_proof.py")
        message = isolated.parent / "message"
        copy_session_modules(message)
        _ = shutil.copytree(Path(herdr.__file__).resolve().parents[1] / "lib", isolated.parent / "lib", dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns("__pycache__", "test_*"))
        for relative in ("accounts/moves.py", "accounts/role_map.py", "accounts/worker_names.py",
                         "agents/member_launch.py", "agents/remote.py", "agents/staff_record.py", "agents/stop_results.py",
                         "agents/worker_lifecycle.py", "message/address.py", "message/session_send.py", "whoami/note_file.py",
                         "production/development_roles.py", "production/document_callers.py", "production/production_doc.py",
                         "production/production_names.py", "production/showrunners.py", "production/staff.py", "production/behavior_check.py"):
            destination = isolated.parent / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            _ = shutil.copy2(Path(herdr.__file__).resolve().parents[1] / relative, destination)
        probe = isolated.parent.parent / "probe.py"
        _ = probe.write_text(
            "from scripts.herdr import herdr, pane_reader; " +
            "pane_reader._PLATFORM='linux'; print(herdr.attached_clients('fixture'))"
        )
        result = subprocess.run([BASH_BINARY, str(isolated.parent / "lib/py"), "--isolated", str(probe)],
                                env={**os.environ, "CLAUDE_PYTHON": sys.executable},
                                capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "ClientsAttached(count=1)\n")
        self.assertEqual(result.stderr, "")

    def test_darwin_running_server_is_adopted_without_spawning_or_clearing(self) -> None:
        spawn, _ = self.detached_server()
        self.configure_herdr(["status", "server"], "status: running\n")
        self.assertIsInstance(herdr.start_server("fixture", 90_000), herdr.ServerAdopted)
        spawn.assert_not_called()
        self.assertEqual(self.commands(), [["--session", "fixture", "status", "server"]])

    def test_darwin_never_clears_a_server_answering_after_our_child_exited(self) -> None:
        _, poll = self.detached_server()
        poll.side_effect = [None, 1]
        self.responses["--session fixture status server"] = [
            {"stdout": "status: stopped\n", "code": 0}, {"stdout": "status: running\n", "code": 0}]
        _ = self.responses_path.write_text(json.dumps(self.responses))
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "herdr server for fixture did not start"):
            _ = herdr.start_server("fixture", 90_000)
        self.assertEqual(self.commands(), [["--session", "fixture", "status", "server"]] * 2 + [
            ["-n", "-P", "-a", "-U", "-u", str(os.getuid()), "-F", "pfn"]])

    def test_darwin_competing_listener_is_adopted_while_our_child_is_alive_or_after_it_exits(self) -> None:
        _, poll = self.detached_server()
        self.darwin_startup_table(f"42 1 {os.getuid()} /fixture/herdr server\n")
        socket = self.root / "config/herdr/sessions/fixture/herdr.sock"
        self.darwin_sockets(f"p77\nf3\nn{socket}\np42\nf4\nn{socket.parent}/other.sock\n")
        for exited in (False, True):
            with self.subTest(exited=exited), patch.object(os, "kill") as stop:
                self.log.unlink(missing_ok=True)
                if exited:
                    poll.side_effect = [None, 1]
                self.responses["--session fixture status server"] = [
                    {"stdout": "status: stopped\n", "code": 0}, {"stdout": "status: running\n", "code": 0}]
                _ = self.responses_path.write_text(json.dumps(self.responses))
                self.assertIsInstance(herdr.start_server("fixture", 90_000), herdr.ServerAdopted)
                if not exited:
                    stop.assert_called_once_with(42, signal.SIGTERM)
                self.assertFalse(any(command[2:3] == ["workspace"] for command in self.commands()))

    def test_darwin_status_answer_without_our_socket_never_clears_workspaces(self) -> None:
        _ = self.detached_server()
        self.darwin_sockets("")
        self.responses["--session fixture status server"] = [
            {"stdout": "status: stopped\n", "code": 0}, {"stdout": "status: running\n", "code": 0}]
        _ = self.responses_path.write_text(json.dumps(self.responses))
        clock = StartupClock()

        def advance(seconds: float) -> None:
            clock.elapsed += seconds

        with (patch.object(time, "monotonic", side_effect=lambda: clock.elapsed),
              patch.object(time, "sleep", side_effect=advance),
              self.assertRaisesRegex(herdr_types.HerdrFailure, "did not start")):
            _ = herdr.start_server("fixture", 250)
        self.assertFalse(any(command[2:3] == ["workspace"] for command in self.commands()))

    def test_darwin_readiness_probes_share_the_startup_deadline(self) -> None:
        _ = self.detached_server()
        clock = StartupClock()
        self.responses["--session fixture status server"] = [
            {"stdout": "status: stopped\n", "code": 0}, {"stdout": "status: running\n", "code": 0}]
        _ = self.responses_path.write_text(json.dumps(self.responses))
        budgets: list[float] = []

        def slow_probe(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            budgets.append(timeout)
            if argv[1] == "-n":
                clock.elapsed += timeout
                raise subprocess.TimeoutExpired(argv, timeout)
            clock.elapsed += 2
            return self.run_fake(argv, timeout)

        with (patch.object(time, "monotonic", side_effect=lambda: clock.elapsed),
              patch.object(pane_reader, "run_program", side_effect=slow_probe),
              self.assertRaisesRegex(herdr_types.HerdrFailure, "did not start")):
            _ = herdr.start_server("fixture", 90_000)
        self.assertEqual(budgets, [10, 8, 6])
        self.assertEqual(clock.elapsed, 10)

    @process_boundary
    def test_darwin_identity_preserves_registry_start_time_and_pins_locale_and_zone(self) -> None:
        self.darwin()
        started = "Thu Oct  1 12:00:00 2026"
        self.configure(["-o", "lstart=,tty=", "-p", "42"], f"  {started} ttys001\n")
        with patch.object(pane_reader, "run_program", wraps=pane_reader.run_program) as probe:
            identity = pane_reader.darwin_process_identity(42)
        self.assertEqual(identity.started, started)
        self.assertEqual(identity.terminal, 1)
        self.assertEqual(tuple(identity), (started, 1))
        self.assertEqual(probe.call_args.args[0], [str(self.fake), "-o", "lstart=,tty=", "-p", "42"])
        self.assertEqual(probe.call_args.kwargs["timeout"], 5)
        environment = cast(dict[str, str], probe.call_args.kwargs["environment"])
        self.assertEqual(environment, {**os.environ, "LC_ALL": "C", "TZ": "UTC"})

    def test_darwin_open_files_preserves_absolute_paths_and_distinguishes_errors_from_no_matches(self) -> None:
        self.darwin()
        rollout = self.root / "account with spaces/sessions/rollout.jsonl"
        self.configure(["-a", "-p", "42", "-Fn"], f"p42\nf8\nn{rollout}\nf9\nnrelative\nf10\nn/dev/ttys001\n")
        self.assertEqual(herdr.darwin_open_files(42), [rollout, Path("/dev/ttys001")])
        self.assertEqual(self.commands(), [["-a", "-p", "42", "-Fn"]])
        self.configure(["-a", "-p", "42", "-Fn"], code=1)
        self.assertEqual(herdr.darwin_open_files(42), [])
        self.configure(["-a", "-p", "42", "-Fn"], code=1, stderr="permission denied")
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "process 42 open files.*permission denied"):
            _ = herdr.darwin_open_files(42)

    def test_darwin_environment_uses_only_the_suffix_after_unchanged_arguments(self) -> None:
        self.darwin()
        command = 'claude --prompt "HERDR_PANE_ID=forged CLAUDE_CONFIG_DIR=/wrong"'
        self.darwin_environment(42, command, "HERDR_PANE_ID=w1:p1 CLAUDE_CONFIG_DIR=/real account VALUE=a=b")
        self.assertEqual(pane_reader.darwin_process_environment(42), {
            "HERDR_PANE_ID": "w1:p1", "CLAUDE_CONFIG_DIR": "/real account", "VALUE": "a=b"})
        self.darwin_environment(43, command, "")
        self.assertEqual(pane_reader.darwin_process_environment(43), {})

    def test_darwin_process_columns_preserve_spaced_executables_and_argument_states(self) -> None:
        self.darwin()
        uid = os.getuid()
        ghostty = "/Applications/Nix Apps/Ghostty.app/Contents/MacOS/ghostty"
        drive = "/Applications/Google Drive.app/Contents/MacOS/Google Drive"
        herdr_path = "/Applications/Nix Apps/herdr"
        self.configure(["-U", str(uid), "-o", "pid=,ppid=,uid=,comm="],
            f"40 1 {uid} {ghostty}\n41 40 {uid} {drive}\n42 40 {uid} {herdr_path}\n" +
            f"43 40 {uid} {herdr_path}\n44 40 {uid} {herdr_path}\n45 40 {uid} {herdr_path}\n")
        self.configure(["-U", str(uid), "-o", "pid=,command="],
            f"40 {ghostty} --working-directory '/work folder'\n41 {drive} --auto_restart_count=1\n" +
            f"42 {herdr_path} --session writing\n43 (herdr)\n44 changed-executable --session writing\n" +
            f"45 {herdr_path} 'unterminated\n")
        rows = pane_reader.darwin_processes()
        self.assertEqual([row.executable for row in rows], [ghostty, drive, *([herdr_path] * 4)])
        self.assertEqual(rows[0].arguments, pane_reader.ReadProcessArguments((ghostty, "--working-directory", "/work folder")))
        self.assertEqual(rows[1].arguments, pane_reader.ReadProcessArguments((drive, "--auto_restart_count=1")))
        self.assertEqual(rows[2].arguments, pane_reader.ReadProcessArguments((herdr_path, "--session", "writing")))
        for row in rows[3:]:
            self.assertIsInstance(row.arguments, pane_reader.UnreadableProcessArguments)
        self.assertEqual(self.commands(), [
            ["-U", str(uid), "-o", "pid=,ppid=,uid=,comm="],
            ["-U", str(uid), "-o", "pid=,command="]])

    def test_darwin_process_listing_keeps_float_timeouts_and_skips_a_timed_out_fallback(self) -> None:
        self.darwin()
        uid = os.getuid()
        self.configure(["-U", str(uid), "-o", "pid=,ppid=,uid=,comm="],
                       f"42 1 {uid} /opt/bin/herdr\n43 1 {uid} /opt/bin/launcher\n")
        self.configure(["-U", str(uid), "-o", "pid=,command="], "42 /opt/bin/herdr --session writing\n")
        for fallback_times_out in (False, True):
            with self.subTest(fallback_times_out=fallback_times_out):
                clock = StartupClock()
                budgets: list[float] = []

                def read(argv: list[str], timeout: float = 10.0, *,
                         environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
                    budgets.append(timeout)
                    clock.elapsed += 0.2
                    if argv[1:] == ["-o", "command=", "-p", "43"]:
                        if fallback_times_out:
                            raise subprocess.TimeoutExpired(argv, timeout)
                        return subprocess.CompletedProcess(argv, 0, "/opt/bin/launcher\n", "")
                    return self.run_fake(argv, timeout, environment=environment)

                with (patch.object(herdr, "time", SimpleNamespace(monotonic=lambda: clock.elapsed)),
                      patch.object(pane_reader, "run_program", read)):
                    rows = pane_reader.darwin_processes(timeout=0.75)
                self.assertEqual([row.pid for row in rows], [42] if fallback_times_out else [42, 43])
                self.assertEqual(rows[0].arguments, pane_reader.ReadProcessArguments(("/opt/bin/herdr", "--session", "writing")))
                self.assertEqual(budgets, [0.75, 0.75, 0.75])

    def test_darwin_unreadable_herdr_arguments_report_unreadable_clients(self) -> None:
        self.darwin()
        uid = os.getuid()
        self.configure(["-U", str(uid), "-o", "pid=,ppid=,uid=,comm="],
                       f"42 1 {uid} /Applications/Nix Apps/herdr\n")
        self.configure(["-U", str(uid), "-o", "pid=,command="], "42 (herdr)\n")
        self.assertIsInstance(herdr.attached_clients("writing"), herdr.ClientsUnreadable)

    def test_darwin_spaced_herdr_path_detects_attached_clients_and_unreadable_environment(self) -> None:
        self.darwin()
        uid = os.getuid()
        executable = "/Applications/Nix Apps/herdr"
        self.configure(["-U", str(uid), "-o", "pid=,ppid=,uid=,comm="], f"42 1 {uid} {executable}\n")
        self.configure(["-U", str(uid), "-o", "pid=,command="], f"42 {executable} session attach writing\n")
        self.assertEqual(herdr.attached_clients("writing"), herdr.ClientsAttached(1))
        self.configure(["-U", str(uid), "-o", "pid=,command="], f"42 {executable}\n")
        self.configure(["-o", "command=", "-p", "42"], code=1, stderr="permission denied")
        self.assertIsInstance(herdr.attached_clients("writing"), herdr.ClientsUnreadable)

    def test_darwin_server_environment_uses_the_exact_listener_not_a_client(self) -> None:
        self.darwin()
        for name, directory in (("fixture", self.root / "config/herdr/sessions/fixture"),
                                ("default", self.root / "config/herdr")):
            with self.subTest(name=name):
                self.darwin_sockets(f"p70\nf3\nn{directory}/herdr.sock\n" +
                                    "p71\nf4\nn->0x1234\n")
                self.darwin_environment(70, "herdr server", "ACCOUNT=kept CLAUDE_CONFIG_DIR=/named account")
                self.darwin_environment(71, "herdr session attach fixture", "ACCOUNT=wrong")
                self.assertEqual(herdr.server_environment(name), {"ACCOUNT": "kept", "CLAUDE_CONFIG_DIR": "/named account"})
                self.assertNotIn(["eww", "-o", "command=", "-p", "71"], self.commands())

    def test_darwin_user_tmux_is_never_attributed_to_its_outer_herdr_pane(self) -> None:
        self.darwin()
        uid = os.getuid()
        self.darwin_process_table(f"70 1 {uid} herdr server\n71 70 {uid} claude\n72 70 {uid} claude\n")
        self.darwin_sockets(f"p70\nf3\nn{self.root}/config/herdr/sessions/writing/herdr.sock\n")
        self.configure(["--session", "writing", "pane", "list"], json.dumps({"result": {"panes": [{'pane_id': 'w1:p1', 'workspace_id': 'w1'}, {'pane_id': 'w1:p2', 'workspace_id': 'w1'}]}}))
        self.darwin_environment(71, "claude", "HERDR_PANE_ID=w1:p1 TMUX_PANE=%1")
        self.darwin_environment(72, "claude", "HERDR_PANE_ID=w1:p2 TMUX_PANE=")
        self.configure(["-a", "-p", "71,72", "-d", "cwd", "-Fpn"],
                       "".join(f"p{pid}\nfcwd\nn{self.root}\n" for pid in (71, 72)))
        self.assertEqual(pane_reader.herdr_place_of(71), pane_reader.NotInHerdr())
        self.assertEqual(pane_reader.herdr_place_of(72), herdr.HerdrPlace("writing", "w1:p2"))
        self.assertEqual([row.pid for row in herdr.herdr_processes()], [72])

    def test_darwin_process_discovery_uses_sockets_uid_cwd_and_real_environment(self) -> None:
        self.darwin()
        uid = os.getuid()
        self.darwin_process_table(
            f"70 1 {uid} herdr server\n71 70 {uid} zsh\n72 71 {uid} claude\n" +
            f"73 71 {uid + 1} claude\n74 71 {uid} claude HERDR_PANE_ID=forged\n" +
            f"75 71 {uid} codex\n76 71 {uid} claude\n77 1 {uid} unrelated 'outside-herdr\n" +
            f"78 1 {uid} holder\n79 1 {uid} holder\n",
            terminals={71: "16/0", 72: "16/0", 78: "16/0", 79: "unreadable"})
        self.darwin_sockets(f"p70\nf3\nn{self.root}/config/herdr/sessions/writing/herdr.sock\n")
        self.configure(["--session", "writing", "pane", "list"], json.dumps({"result": {"panes": [{'pane_id': 'w1:p1', 'workspace_id': 'w1'}, {'pane_id': 'w1:p2', 'workspace_id': 'w1'}]}}))
        self.darwin_environment(71, "zsh", "HERDR_PANE_ID=w1:p1 CODEX_THREAD_ID=unit")
        self.darwin_environment(72, "claude", "HERDR_PANE_ID=w1:p1")
        self.darwin_environment(74, "claude HERDR_PANE_ID=forged", "")
        self.configure(["-o", "command=", "-p", "75"], code=1, stderr="vanished")
        self.darwin_environment(76, "claude", "HERDR_PANE_ID=w1:p2")
        cwd_command = ["-a", "-p", "71,72,74,75,76", "-d", "cwd", "-Fpn"]
        self.configure(cwd_command, "p72\nfcwd\nn/work folder\np71\nfcwd\nn/work folder\n", code=1, stderr="gone")
        with patch.object(shlex, "split", wraps=shlex.split) as split:
            rows = herdr.herdr_processes()
        self.assertNotIn(call(" 'outside-herdr"), split.call_args_list)
        self.assertCountEqual(rows, [
            herdr.HerdrProcess(71, herdr.HerdrPlace("writing", "w1:p1"), {"CODEX_THREAD_ID": "unit"}, "zsh", "/work folder"),
            herdr.HerdrProcess(72, herdr.HerdrPlace("writing", "w1:p1"), {}, "claude", "/work folder"),
            herdr.HerdrProcess(76, herdr.HerdrPlace("writing", "w1:p2"), {}, "claude",
                               herdr.UnreadableCwd("process 76 cwd: stderr: gone"))])
        self.assertEqual([command for command in self.commands() if "cwd" in command], [cwd_command])
        ancestry = next(row.ancestry for row in rows if row.pid == 72)
        self.assertEqual(ancestry.relative_to_shell(72, 71), herdr.PaneShellAncestry.DESCENDANT)
        self.assertEqual(ancestry.relative_to_shell(77, 71), herdr.PaneShellAncestry.OUTSIDE)
        self.assertEqual(ancestry.relative_to_shell(73, 71), herdr.PaneShellAncestry.UNKNOWN)
        self.assertTrue(ancestry.is_detached_from_shell(77, 71))
        self.assertFalse(ancestry.is_detached_from_shell(78, 71))
        self.assertFalse(ancestry.is_detached_from_shell(79, 71))
        self.configure(cwd_command, "p72\nfcwd\nn/second folder\np71\nfcwd\nn/first folder\np76\nfcwd\nn/third folder\n")
        self.assertEqual({row.pid: row.working_directory for row in herdr.herdr_processes()},
                         {71: "/first folder", 72: "/second folder", 76: "/third folder"})
        self.assertEqual(pane_reader.herdr_place_of(72), herdr.HerdrPlace("writing", "w1:p1"))
        self.assertEqual(pane_reader.herdr_place_of(74), pane_reader.NotInHerdr())
        for pid in (73, 77):
            self.assertNotIn(["eww", "-o", "command=", "-p", str(pid)], self.commands())

    def test_darwin_live_marked_process_remains_placed_when_cwd_is_unreadable(self) -> None:
        self.darwin()
        uid = os.getuid()
        self.darwin_process_table(
                       f"70 1 {uid} herdr server\n71 70 {uid} zsh\n72 71 {uid} claude\n")
        self.darwin_sockets(f"p70\nf3\nn{self.root}/config/herdr/sessions/writing/herdr.sock\n")
        self.configure(["--session", "writing", "pane", "list"], json.dumps({"result": {"panes": [{'pane_id': 'w1:p1', 'workspace_id': 'w1'}]}}))
        self.darwin_environment(71, "zsh", "HERDR_PANE_ID=w1:p1 CODEX_THREAD_ID=unit")
        self.darwin_environment(72, "claude", "HERDR_PANE_ID=w1:p1")
        for output, code, error in (("", 1, "permission denied"), ("p72\nfcwd\n", 0, ""),
                                    ("n/one\nn/two\n", 0, "")):
            with self.subTest(output=output, code=code):
                self.configure(["-a", "-p", "71,72", "-d", "cwd", "-Fpn"], output, code, error)
                processes = {process.pid: process for process in herdr.herdr_processes()}
                self.assertCountEqual(processes, [71, 72])
                self.assertEqual(processes[71].marks, {"CODEX_THREAD_ID": "unit"})
                for process in processes.values():
                    self.assertIsInstance(process.working_directory, herdr.UnreadableCwd)
                    self.assertEqual(process.place, herdr.HerdrPlace("writing", "w1:p1"))
                self.assertEqual(pane_reader.herdr_place_of(72), herdr.HerdrPlace("writing", "w1:p1"))

    def test_darwin_attached_clients_exclude_other_users_and_noninteractive_commands(self) -> None:
        self.darwin()
        uid = os.getuid()
        commands = ["herdr session attach writing", "herdr --session writing", "herdr",
                    "herdr --session writing server", "herdr --session writing pane read p1",
                    "herdr --session writing agent list", "herdr --session writing status", "herdr session attach other"]
        table = "".join(f"{80 + index} 1 {uid} {command}\n" for index, command in enumerate(commands))
        self.darwin_process_table(table + f"99 1 {uid + 1} herdr session attach writing\n")
        self.darwin_environment(81, commands[1], "")
        self.darwin_environment(82, "herdr", "HERDR_SESSION=writing")
        self.assertEqual(herdr.attached_clients("writing"), herdr.ClientsAttached(3))
        self.assertEqual(herdr.attached_clients("missing"), herdr.NoClientAttached())
        for pid in (83, 84, 85, 86, 99):
            self.assertNotIn(["eww", "-o", "command=", "-p", str(pid)], self.commands())
        self.configure(["-U", str(uid), "-o", "pid=,ppid=,uid=,comm="], code=1, stderr="cannot read processes")
        self.assertIsInstance(herdr.attached_clients("writing"), herdr.ClientsUnreadable)

    def test_darwin_attached_clients_skip_clients_confirmed_gone_during_environment_reads(self) -> None:
        self.darwin()
        uid = os.getuid()
        for stage in ("command", "environment", "confirmation"):
            with self.subTest(stage=stage):
                self.log.unlink(missing_ok=True)
                self.darwin_process_table(f"81 1 {uid} herdr\n82 1 {uid} herdr session attach writing\n")
                self.darwin_environment(81, "herdr", "HERDR_SESSION=writing")
                if stage == "environment":
                    self.configure(["eww", "-o", "command=", "-p", "81"], code=1)
                elif stage == "confirmation":
                    self.responses["-o command= -p 81"] = [
                        {"stdout": "herdr\n", "code": 0}, {"stdout": "", "code": 1}]
                    _ = self.responses_path.write_text(json.dumps(self.responses))
                else:
                    self.configure(["-o", "command=", "-p", "81"], code=1)
                with patch.object(os, "kill", side_effect=ProcessLookupError("no such process")) as probe:
                    self.assertEqual(herdr.attached_clients("writing"), herdr.ClientsAttached(1))
                probe.assert_called_once_with(81, 0)
                self.assertIn(["-o", "command=", "-p", "81"], self.commands())

    def test_darwin_attached_clients_skip_clients_confirmed_gone_between_process_scans(self) -> None:
        self.darwin()
        uid = os.getuid()
        self.darwin_process_table(f"81 1 {uid} herdr\n82 1 {uid} herdr session attach writing\n")
        self.configure(["-U", str(uid), "-o", "pid=,command="], "82 herdr session attach writing\n")
        self.configure(["-o", "command=", "-p", "81"], code=1)
        with patch.object(os, "kill", side_effect=ProcessLookupError("no such process")) as probe:
            self.assertEqual(herdr.attached_clients("writing"), herdr.ClientsAttached(1))
        probe.assert_called_once_with(81, 0)
        self.assertEqual(self.commands(), [
            ["-U", str(uid), "-o", "pid=,ppid=,uid=,comm="],
            ["-U", str(uid), "-o", "pid=,command="],
            ["-o", "command=", "-p", "81"]])

    def test_darwin_attached_clients_preserve_unconfirmed_process_read_failures(self) -> None:
        self.darwin()
        uid = os.getuid()
        failures: list[tuple[str, CommandResponse, OSError | None]] = [
            ("pid still exists", {"stdout": "", "code": 1}, None),
            ("pid probe denied", {"stdout": "", "code": 1}, PermissionError("not permitted")),
            ("pid probe failed", {"stdout": "", "code": 1}, OSError("probe failed")),
            ("ps permission denied", {"stdout": "", "stderr": "permission denied", "code": 1},
             ProcessLookupError("no such process")),
            ("ps partial output", {"stdout": "herdr\n", "code": 1}, ProcessLookupError("no such process")),
            ("ps malformed output", {"stdout": "(herdr)\n", "code": 0}, ProcessLookupError("no such process")),
            ("ps empty success", {"stdout": "", "code": 0}, ProcessLookupError("no such process")),
        ]
        for stage in ("environment read", "argument scan"):
            for reason, response, probe_error in failures:
                with self.subTest(stage=stage, reason=reason):
                    self.log.unlink(missing_ok=True)
                    self.darwin_process_table(f"81 1 {uid} herdr\n82 1 {uid} herdr session attach writing\n")
                    self.darwin_environment(81, "herdr", "HERDR_SESSION=writing")
                    if stage == "argument scan":
                        self.configure(["-U", str(uid), "-o", "pid=,command="], "82 herdr session attach writing\n")
                    self.responses["-o command= -p 81"] = response
                    _ = self.responses_path.write_text(json.dumps(self.responses))
                    with patch.object(os, "kill", side_effect=probe_error, return_value=None) as probe:
                        self.assertIsInstance(herdr.attached_clients("writing"), herdr.ClientsUnreadable)
                    if reason in {"pid still exists", "pid probe denied", "pid probe failed"}:
                        probe.assert_called_once_with(81, 0)
                    else:
                        probe.assert_not_called()

    def test_darwin_handoff_finds_reparented_pane_shells_and_their_agents(self) -> None:
        self.darwin()
        uid = os.getuid()
        self.darwin_process_table(
                       f"70 1 {uid} herdr server\n71 1 {uid} zsh\n72 71 {uid} claude\n")
        self.darwin_sockets(f"p70\nf3\nn{self.root}/config/herdr/sessions/writing/herdr.sock\n")
        self.configure(["--session", "writing", "pane", "list"],
                       json.dumps({"result": {"panes": [{"pane_id": "w1:p1", "label": "kept"}]}}))
        self.configure(["--session", "writing", "pane", "process-info", "--pane", "w1:p1"],
                       json.dumps({"result": {"process_info": {"shell_pid": 71}}}))
        for pid, command in ((71, "zsh"), (72, "claude")):
            self.darwin_environment(pid, command, "HERDR_PANE_ID=w1:p1")
        self.configure(["-a", "-p", "71,72", "-d", "cwd", "-Fpn"],
                       "".join(f"p{pid}\nfcwd\nn/work\n" for pid in (71, 72)))
        self.assertCountEqual([row.pid for row in herdr.herdr_processes()], [71, 72])
        self.assertEqual(pane_reader.herdr_place_of(72), herdr.HerdrPlace("writing", "w1:p1"))
        self.assertEqual(pane_reader.herdr_places({72}).placements, {72: herdr.HerdrPlace("writing", "w1:p1")})

    def test_darwin_placement_filter_reads_only_the_selected_servers(self) -> None:
        self.darwin()
        uid = os.getuid()
        self.darwin_process_table(f"70 1 {uid} herdr server\n71 70 {uid} codex\n"
                                  + f"80 1 {uid} herdr server\n81 80 {uid} codex\n")
        self.darwin_sockets(f"p70\nf3\nn{self.root}/config/herdr/herdr.sock\n"
                            + f"p80\nf3\nn{self.root}/config/herdr/sessions/other/herdr.sock\n")
        self.configure(["--session", "default", "pane", "list"],
                       json.dumps({"result": {"panes": [{"pane_id": "w1:p1"}]}}))
        self.darwin_environment(71, "codex", "HERDR_PANE_ID=w1:p1")

        self.assertEqual(pane_reader.herdr_places({71, 99}).placements, {71: herdr.HerdrPlace("default", "w1:p1")})
        pane_lists = [command for command in self.commands() if command[2:4] == ["pane", "list"]]
        self.assertEqual(pane_lists, [["--session", "default", "pane", "list"]])

    def test_timed_conversation_batches_shells_but_one_pane_stays_local(self) -> None:
        panes = [{"pane_id": pane, "workspace_id": "w1"} for pane in ("first", "second")]
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": panes}}))
        first = ["pane", "process-info", "--pane", "first"]
        self.configure_herdr(first, json.dumps({"result": {"process_info": {"shell_pid": 11}}}))

        def placement() -> pane_reader.HerdrProcessPlacements:
            shells = pane_reader.LivePanePlaces("fixture").shells()
            return pane_reader.HerdrProcessPlacements({33: shells[11]})

        for fallback in (False, True):
            scan = pane_reader.CodexProcessScan(self.proc, [(33, ["codex"])], [], [])
            self.log.unlink(missing_ok=True)
            with (self.subTest(fallback=fallback), operation_deadline.within(time.monotonic() + 30),
                  patch.object(pane_reader, "codex_process_scan", return_value=scan),
                  patch.object(codex_daemon, "read_daemons", return_value=[]),
                  patch.object(pane_reader, "process_environment", return_value={}),
                  patch.object(pane_reader, "herdr_places", side_effect=placement),
                  patch.object(pane_reader, "codex_pane_process", return_value=pane_reader.NativeAgentProcess(
                      pane_reader.PaneSessionReport("thread"), "start", {})),
                  patch.object(pane_reader.HerdrReader, "socket_request", side_effect=[
                      OSError() if fallback else {"process_info": {"shell_pid": 11}},
                      {"process_info": {"shell_pid": 22}}]) as request):
                self.assertEqual(herdr.read_conversation("thread", "codex"), herdr.LiveConversation("codex", (33,)))
                self.assertEqual(request.call_args_list, [call("pane.process_info", pane_id=pane["pane_id"]) for pane in panes])
                commands = [["--session", "fixture", "pane", "list"]]
                if fallback:
                    commands.append(["--session", "fixture", *first])
                self.assertEqual(self.commands(), commands)
                with herdr.observation_snapshot():
                    _ = self.herdr.result(*first)
                self.assertEqual(self.commands(), [*commands, ["--session", "fixture", *first]])
                self.assertEqual(request.call_count, 2)

    def test_report_batches_shell_pids_for_several_panes(self) -> None:
        panes: list[dict[str, object]] = [{"pane_id": f"w1:p{n}", "terminal_id": f"terminal-{n}",
                                          "workspace_id": "w1"} for n in range(3)]
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": panes}}))
        for n in range(3):
            self.configure_herdr(["pane", "process-info", "--pane", f"w1:p{n}"],
                json.dumps({"result": {"process_info": {"shell_pid": 998070 + n}}}))
        process_reads: list[str] = []
        def server(*_arguments: object) -> object:
            replies = io.BytesIO()
            def send(data: bytes) -> None:
                request = cast(dict[str, object], json.loads(data.splitlines()[0]))
                params = cast(dict[str, object], request["params"])
                pane = str(params["pane_id"])
                process_reads.append(pane)
                _ = replies.write((json.dumps({"id": pane, "result": {"process_info": {
                    "shell_pid": 998070 + int(pane[-1])}}}) + "\n").encode())
                _ = replies.seek(0)
            return nullcontext(SimpleNamespace(connect=Mock(), sendall=send, settimeout=Mock(), recv=replies.read))

        for repeated_scope in (False, True):
            with self.subTest(repeated_scope=repeated_scope):
                self.log.unlink(missing_ok=True)
                process_reads.clear()
                with patch("socket.socket", side_effect=server) as connection:
                    with herdr.pane_evidence_run():
                        with herdr.observation_snapshot(), pane_reader.pane_snapshot():
                            self.assertEqual(pane_reader._pane_shell_pids("fixture"), list(range(998070, 998073)))  # pyright: ignore[reportPrivateUsage]
                            self.assertEqual(pane_reader._pane_shell_pids("fixture"), list(range(998070, 998073)))  # pyright: ignore[reportPrivateUsage]
                            if repeated_scope:
                                pane = panes[0]
                                with redirect_stderr(io.StringIO()):
                                    scan = self.herdr.scan_row_panes(staff.StaffSnapshot(()), [pane])
                                self.assertEqual([item.pane for item in scan.unknown], ["w1:p0"])
                        if repeated_scope:
                            with herdr.observation_snapshot():
                                _ = self.herdr.result("pane", "process-info", "--pane", "w1:p1")
                    if repeated_scope:
                        self.assertEqual(process_reads.count("w1:p0"), 1)
                        self.assertEqual(connection.call_count, 2 * len(panes) - 1)
                        self.assertEqual(self.commands(), [["--session", "fixture", "pane", "list"]] * 2)
                    else:
                        self.assertEqual(self.commands(), [["--session", "fixture", "pane", "list"]])
                        self.assertEqual(connection.call_count, len(panes))

    def test_report_lists_copy_changed_rows_without_deep_copies(self) -> None:
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
            {"pane_id": "w1:p1", "workspace_id": "w1", "label": "original"}]}}))
        with (herdr.observation_snapshot(),
              patch.object(herdr, "deepcopy", side_effect=AssertionError("unneeded deep copy"), create=True)):
            first = self.herdr.listed("pane")
            first[0]["label"] = "changed"
            self.assertEqual(self.herdr.listed("pane")[0]["label"], "original")

    def test_binary_missing_and_override(self) -> None:
        self.assertEqual(pane_reader.herdr_binary(), str(self.fake))
        absent = self.root / "no-profile" / "herdr"
        with (patch.dict(os.environ, {"HERDR_BIN": ""}), patch.object(shutil, "which", return_value=None),
              patch.object(installed_tools, "profile_tool_paths", return_value=(absent,))):
            with self.assertRaisesRegex(herdr_types.HerdrMissing, "herdr is not installed"):
                _ = pane_reader.herdr_binary()
        with patch.dict(os.environ, {"HERDR_BIN": ""}), patch.object(shutil, "which", return_value="/fixture/herdr"):
            self.assertEqual(pane_reader.herdr_binary(), "/fixture/herdr")
        # A system unit PATH has no profile folder; the profile place still finds herdr.
        profile = self.root / "profile" / "herdr"
        profile.parent.mkdir()
        _ = profile.write_text("#!/bin/sh\n")
        profile.chmod(0o755)
        with (patch.dict(os.environ, {"HERDR_BIN": ""}), patch.object(shutil, "which", return_value=None),
              patch.object(installed_tools, "profile_tool_paths", return_value=(absent, profile))):
            self.assertEqual(pane_reader.herdr_binary(), str(profile))

    def test_argv_and_refusal_preserve_code_and_message(self) -> None:
        self.assertEqual(self.herdr.argv("pane", "list"), [str(self.fake), "--session", "fixture", "pane", "list"])
        self.configure_herdr(["pane", "list"], code=1, stderr=json.dumps({"error": {"code": "not_found", "message": "missing pane"}}))
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "not_found: missing pane") as raised:
            _ = self.herdr.panes()
        self.assertEqual(raised.exception.code, "not_found")

    def test_invalid_json_is_a_library_failure(self) -> None:
        self.configure_herdr(["pane", "list"], "[]")
        with self.assertRaises(herdr_types.HerdrFailure):
            _ = self.herdr.panes()

    def test_session_of_keeps_the_terminal_but_clears_the_conversation_after_claude_exits(self) -> None:
        pane, session_id = "w1:p2", "71356b6b-bf7b-4996-b27e-49da9f90b719"
        start = self.configure_tab_start(pane, "alpha", session_id)
        self.configure_herdr(["workspace", "list"], json.dumps({"result": {"workspaces": [
            {"workspace_id": "w1", "label": "production"}]}}))
        marks = {"HERDR_SESSION": "fixture", "HERDR_PANE_ID": pane}
        _ = self.process(4241, 1, ["zsh"], marks)
        running = self.process(4242, 4241, ["claude"], marks)
        client = self.herdr
        self.assertEqual(client.tab_sessions()[0], herdr.TabSession(pane, "alpha", "production", None))
        _ = client.run(*start)
        self.assertTrue(running.exists())
        expected = herdr.TabSession(pane, "alpha", "production", session_id)
        self.assertEqual(client.tab_sessions()[0], expected)
        terminal = client.panes()[0].get("terminal_id", "")
        self.assertTrue(terminal)
        shutil.rmtree(running)
        self.assertFalse(running.exists())
        self.assertEqual(client.tab_sessions()[0], herdr.TabSession(pane, "alpha", "production", None))
        raw = pane_reader.json_object(pane_reader.json_items(client.result("pane", "list")["panes"], "panes")[0], "pane")
        self.assertEqual(raw["workspace_id"], "w1")
        self.assertIsNone(raw["agent_session"])
        self.assertEqual(raw["terminal_id"], terminal)

    def test_moved_terminal_clears_its_conversation_when_the_agent_with_old_pane_marks_exits(self) -> None:
        pane, session_id = "w1:p2", "71356b6b-bf7b-4996-b27e-49da9f90b719"
        start = self.configure_tab_start(pane, "alpha", session_id)
        marks = {"HERDR_SESSION": "fixture", "HERDR_PANE_ID": pane}
        shell = self.process(4241, 1, ["zsh"], marks)
        agent = self.process(4242, 4241, ["claude"], marks)
        _ = self.herdr.run(*start)
        before = self.herdr.panes()[0]
        self.assertEqual(before["session_id"], session_id)
        terminal = before.get("terminal_id", "")
        self.assertTrue(terminal)
        self.configure_herdr(["pane", "move", pane, "--new-tab", "--workspace", "w2"], json.dumps({"result": {
            "move_result": {"changed": True, "created_tab": {"tab_id": "w2:t7"}, "pane": {"pane_id": "w2:p9"}}}}))
        moved = "w2:p9"
        _ = self.herdr.result("pane", "move", pane, "--new-tab", "--workspace", "w2")
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
            {"pane_id": moved, "label": "alpha"}]}}))
        after_move = self.herdr.panes()[0]
        self.assertEqual(after_move["session_id"], session_id)
        self.assertEqual(after_move.get("terminal_id"), terminal)
        inherited = (shell / "environ").read_bytes()
        shutil.rmtree(agent)
        after_exit = self.herdr.panes()[0]
        self.assertEqual(after_exit["pane_id"], moved)
        self.assertIsNone(after_exit["session_id"])
        self.assertEqual(after_exit.get("terminal_id"), terminal)
        self.assertEqual((shell / "environ").read_bytes(), inherited)

    def test_a_failed_agent_start_does_not_supply_a_pane_conversation(self) -> None:
        start = self.configure_tab_start("w1:p2", "alpha", "71356b6b-bf7b-4996-b27e-49da9f90b719")
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
            {"pane_id": "w1:p2", "label": "alpha", "terminal_id": "terminal-alpha"}]}}))
        self.configure_herdr(start, code=1, stderr="agent failed to start")
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "agent failed to start"):
            _ = self.herdr.run(*start)
        self.assertEqual(self.herdr.panes(), [{"pane_id": "w1:p2", "label": "alpha",
                                               "workspace_id": "w1", "session_id": None,
                                               "terminal_id": "terminal-alpha"}])

    def test_an_agent_start_with_a_missing_required_path_does_not_supply_a_conversation(self) -> None:
        start = self.configure_tab_start("w1:p2", "alpha", "71356b6b-bf7b-4996-b27e-49da9f90b719")
        self.responses[" ".join(["--session", "fixture", *start])] = {
            "stdout": "{}", "code": 0, "require_paths": [str(self.root / "missing")]}
        self.configure([], "")
        result = self.run_fake(self.herdr.argv(*start))
        self.assertEqual(result.returncode, 98)
        self.assertIn("fixture required path missing", result.stderr)
        self.assertEqual(self.herdr.tab_sessions()[0], herdr.TabSession("w1:p2", "alpha", "", None))

    def test_tab_sessions_reads_panes_once_and_joins_workspace_labels_once(self) -> None:
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
            {"pane_id": "w1:p2", "workspace_id": "w2", "label": "alpha",
             "agent_session": {"agent": "claude", "kind": "id", "source": "herdr:claude", "value": "sid-alpha"}},
            {"pane_id": "w2:p1", "workspace_id": "w1", "label": "beta", "agent_session": None}]}}))
        self.configure_herdr(["workspace", "list"], json.dumps({"result": {"workspaces": [
            {"workspace_id": "w1", "label": "first"}, {"workspace_id": "w2", "label": "second"}]}}))
        client = self.herdr
        with patch.object(client, "panes", wraps=client.panes) as read_panes:
            self.assertEqual(client.tab_sessions(), [herdr.TabSession("w1:p2", "alpha", "second", "sid-alpha"),
                                                     herdr.TabSession("w2:p1", "beta", "first", None)])
        read_panes.assert_called_once_with()
        self.assertEqual(self.commands(), [["--session", "fixture", "pane", "list"],
                                           ["--session", "fixture", "workspace", "list"]])

    def test_tab_sessions_keeps_panes_without_a_label(self) -> None:
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
            {"pane_id": "w1:p1"}, {"pane_id": "w1:p2", "label": None},
            {"pane_id": "w1:p3", "label": "named"}]}}))
        self.assertEqual(self.herdr.tab_sessions(), [herdr.TabSession("w1:p1", "", "", None),
                                                    herdr.TabSession("w1:p2", "", "", None),
                                                    herdr.TabSession("w1:p3", "named", "", None)])

    def test_tab_sessions_keeps_panes_with_missing_or_unlabelled_workspaces(self) -> None:
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
            {"pane_id": "w1:p1", "label": "missing"}, {"pane_id": "w2:p1", "label": "unlabelled"}]}}))
        self.configure_herdr(["workspace", "list"], json.dumps({"result": {"workspaces": [
            {"workspace_id": "w2", "label": None}]}}))
        self.assertEqual(self.herdr.tab_sessions(), [herdr.TabSession("w1:p1", "missing", "", None),
                                                     herdr.TabSession("w2:p1", "unlabelled", "", None)])

    def test_panes_reads_session_values_and_allows_absent_conversations(self) -> None:
        sessions: tuple[object, ...] = (None, {}, {"value": None}, {"value": "sid-alpha"})
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
            {"pane_id": f"w1:p{index}", "workspace_id": "w2", "label": "alpha", "agent_session": session,
             "terminal_id": f"terminal-{index}"}
            for index, session in enumerate(sessions)]}}))
        self.assertEqual(self.herdr.panes(), [
            {"pane_id": f"w1:p{index}", "workspace_id": "w2", "label": "alpha", "session_id": session_id,
             "terminal_id": f"terminal-{index}"}
            for index, session_id in enumerate((None, None, None, "sid-alpha"))])

    def test_panes_preserves_tab_and_focus_when_the_transport_supplies_them(self) -> None:
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
            {"pane_id": "w1:p1", "terminal_id": "terminal-w1:p1", "workspace_id": "w1", "tab_id": "w1:t1", "focused": True},
            {"pane_id": "w1:p2", "terminal_id": "terminal-w1:p2", "workspace_id": "w1", "tab_id": "w1:t1", "focused": False},
            {"pane_id": "w2:p1", "terminal_id": "terminal-w2:p1", "workspace_id": "w2"}]}}))

        self.assertEqual(self.herdr.panes(), [
            {"pane_id": "w1:p1", "terminal_id": "terminal-w1:p1", "workspace_id": "w1",
             "label": None, "session_id": None, "tab_id": "w1:t1", "focused": True},
            {"pane_id": "w1:p2", "terminal_id": "terminal-w1:p2", "workspace_id": "w1",
             "label": None, "session_id": None, "tab_id": "w1:t1", "focused": False},
            {"pane_id": "w2:p1", "terminal_id": "terminal-w2:p1", "workspace_id": "w2",
             "label": None, "session_id": None}])

    def test_session_list_keeps_running_only(self) -> None:
        rows: list[herdr.SessionEntry] = [
            {"name": "live", "running": True, "default": False, "session_dir": "/live", "socket_path": "/live/socket"},
            {"name": "stopped", "running": False, "default": True, "session_dir": "/stopped", "socket_path": "/stopped/socket"},
        ]
        self.configure(["--session", "default", "session", "list", "--json"], json.dumps({"sessions": rows}))
        self.assertEqual(herdr.live_sessions(), rows[:1])

    def test_reboot_blocks_both_server_start_functions(self) -> None:
        path = self.root / "config/herdr/sessions/agents/reboot.lock"
        path.parent.mkdir(parents=True)
        with (path.open("a") as external, patch.object(pane_reader, "run_program") as command,
              patch("scripts.lib.detached.start_detached") as detach):
            fcntl.flock(external, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(herdr.RebootLockBusy):
                _ = herdr.start_server("agents", 1_000)
            with (patch.object(pane_reader, "_PLATFORM", "darwin"), self.assertRaises(herdr.RebootLockBusy)):
                _ = herdr.restore_server("agents", 1_000, session_kind=herdr.NonDesktopSession())
        command.assert_not_called()
        detach.assert_not_called()

    def test_server_start_skips_running_server(self) -> None:
        self.configure_herdr(["status", "server"], "server:\nstatus: running\n")
        self.configure_herdr(["workspace", "list"], json.dumps({
            "result": {"workspaces": [{"workspace_id": "w1"}]},
        }))
        outcome = herdr.start_server("fixture", 10_000)
        self.assertIsInstance(outcome, herdr.ServerAdopted)
        self.assertEqual(self.commands(), [["--session", "fixture", "status", "server"]])

    def test_server_start_does_not_poll_after_a_unit_creation_failure(self) -> None:
        self.configure_herdr(["status", "server"], "status: stopped\n")
        creation = self.server_creation()
        self.configure(creation, code=1, stderr="fixture manager unavailable")
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "fixture manager unavailable"):
            _ = herdr.start_server("fixture", 10_000)
        self.assertEqual(self.commands(), [["--session", "fixture", "status", "server"], scope_probe(), creation])

    def test_server_start_polls_after_launch(self) -> None:
        self.responses["--session fixture status server"] = [
            {"stdout": "status: stopped\n", "code": 0}, {"stdout": "status: running\n", "code": 0},
        ]
        _ = self.responses_path.write_text(json.dumps(self.responses))
        outcome = herdr.start_server("fixture", 10_000)
        self.assertIsInstance(outcome, herdr.ServerCreated)
        self.assertEqual(self.commands(), [
            ["--session", "fixture", "status", "server"],
            scope_probe(),
            self.server_creation(),
            ["--session", "fixture", "status", "server"],
            ["--user", "is-active", "herdr-fixture.service"],
        ])


    def test_the_shared_session_starts_its_boot_unit_and_keeps_its_restored_layout(self) -> None:
        shared = self.root / "config/herdr/shared-session"
        shared.parent.mkdir(parents=True)
        _ = shared.write_text("fixture\n")
        self.configure(["--user", "show", "-p", "FragmentPath", "--value", "herdr-fixture.service"],
                       "/etc/systemd/user/herdr-fixture.service\n")
        self.responses["--session fixture status server"] = [
            {"stdout": "status: stopped\n", "code": 0},
            {"stdout": "status: running\n", "code": 0},
        ]
        _ = self.responses_path.write_text(json.dumps(self.responses))
        started = [
            ["--session", "fixture", "status", "server"],
            ["--user", "show", "-p", "FragmentPath", "--value", "herdr-fixture.service"],
            ["--user", "start", "herdr-fixture.service"],
            ["--session", "fixture", "status", "server"],
            ["--user", "is-active", "herdr-fixture.service"],
        ]
        _ = herdr.start_server("fixture", 10_000)
        self.assertEqual(self.commands(), started)
        _ = shared.with_name("config.toml").write_text("[session]\nresume_agents_on_restore = false\n")
        self.log.unlink()
        _ = self.responses_path.write_text(json.dumps(self.responses | {"--session fixture status server": [
            {"stdout": "status: stopped\n", "code": 0}, {"stdout": "status: running\n", "code": 0}]}))
        _ = herdr.start_server("fixture", 10_000)
        self.assertEqual(self.commands(), started)
        # The boot unit sets its own properties and shell: no probe, no wrapper.
        self.assertFalse((self.root / "home/.local/state/herdr").exists())

    def test_answering_server_with_inactive_spawned_unit_is_never_cleared(self) -> None:
        self.configure(["--user", "is-active", "herdr-fixture.service"], "inactive\n", code=3)
        self.configure_herdr(["workspace", "list"], json.dumps({
            "result": {"workspaces": [{"workspace_id": "w1"}]},
        }))
        self.responses["--session fixture status server"] = [
            {"stdout": "status: stopped\n", "code": 0},
            {"stdout": "status: running\n", "code": 0},
        ]
        _ = self.responses_path.write_text(json.dumps(self.responses))
        self.assertIsInstance(herdr.start_server("fixture", 10_000), herdr.ServerAdopted)
        self.assertEqual(self.commands(), [
            ["--session", "fixture", "status", "server"],
            scope_probe(),
            self.server_creation(),
            ["--session", "fixture", "status", "server"],
            ["--user", "is-active", "herdr-fixture.service"],
        ])

    def test_stop_stops_only_named_active_unit(self) -> None:
        herdr.stop_session("fixture")
        self.assertEqual(self.commands(), [
            ["--session", "fixture", "server", "stop"], ["--user", "is-active", "herdr-fixture.service"],
            ["--user", "stop", "herdr-fixture.service"],
        ])

    def share(self) -> None:
        folder = self.root / "config/herdr"
        folder.mkdir(parents=True, exist_ok=True)
        _ = (folder / "shared-session").write_text("fixture\n")

    def test_programs_and_servers_never_inherit_a_units_marks(self) -> None:
        with patch.dict(os.environ, {"SHOWRUNNER_" + "UNIT": "show/demo-unit", "SHOWRUNNER_" + "UNIT_ID": "id-demo", "KEPT": "yes"}), \
                patch.object(subprocess, "run") as run:
            _ = pane_reader.run_program(["true"])
            given = cast(dict[str, str], run.call_args.kwargs["env"])
            self.assertEqual(given["KEPT"], "yes")
            self.assertNotIn(('' + 'SHOWRUNNER_' + 'UNIT'), given)
            self.assertNotIn(('' + 'SHOWRUNNER_' + 'UNIT_ID'), given)
            _ = pane_reader.run_program(["true"], environment={('' + 'SHOWRUNNER_' + 'UNIT'): "explicit"})
            self.assertEqual(run.call_args.kwargs["env"], {})

    def test_shared_session_is_agents_until_named(self) -> None:
        self.assertEqual(herdr.shared_session(), "agents")
        self.share()
        self.assertEqual(herdr.shared_session(), "fixture")

    def test_attach_hint_names_the_shared_session_workspace_and_tab(self) -> None:
        self.assertEqual(herdr.attach_hint("build-followups", "alpha"),
                         "herdr session attach agents, workspace build-followups, tab alpha")
        self.share()
        self.assertEqual(herdr.attach_hint("solo", "solo"),
                         "herdr session attach fixture, workspace solo, tab solo")

    def test_open_tab_places_a_clone_after_its_source_without_moving_other_tabs(self) -> None:
        client = self.herdr
        source: pane_reader.PaneIdentity = {"pane_id": "w1:p1", "workspace_id": "w1", "tab_id": "w1:t1",
            "terminal_id": "fixture-terminal", "label": "alpha", "session_id": None}
        tabs = [{"tab_id": "w1:t1"}, {"tab_id": "w1:t2"}]
        result = {"root_pane": {"pane_id": "w1:p3"}, "tab": {"tab_id": "w1:t3"}}
        fork: pane_reader.PaneIdentity = {**source, "pane_id": "w1:p3", "tab_id": "w1:t3", "terminal_id": "fork-terminal"}
        with (patch.object(client, "pane_row", side_effect={"w1:p1": source, "w1:p3": fork}.__getitem__),
              patch.object(client, "listed", return_value=tabs) as listed,
              patch.object(client, "result", return_value=result) as create,
              patch.object(client, "run", return_value=""),
              patch.object(client, "socket_request") as move,
              patch.object(client, "save_layout"),
              patch.object(client, "order_tabs") as order):
            self.assertEqual(client.open_tab("", "alpha-copy", "/repo", {}, after_pane="w1:p1"),
                             herdr.PlacedForkTab("w1:p3", "fork-terminal"))
        listed.assert_called_once_with("tab", "--workspace", "w1")
        create.assert_called_once_with("tab", "create", "--workspace", "w1", "--label", "alpha-copy",
                                      "--cwd", "/repo", "--env", "HERDR_AGENT_PANE=1", "--no-focus")
        move.assert_called_once_with("tab.move", tab_id="w1:t3", insert_index=1)
        order.assert_not_called()

    def test_open_tab_creates_the_production_workspace_once_then_adds_tabs(self) -> None:
        boss = fixture_member("showrunner", name="boss")
        members = {"boss": boss, "alpha": fixture_member("worker", name="alpha", parent=boss.id)}
        options = ["--label", "boss", "--cwd", "/repo", "--env",
                   "CLAUDE_CODE_SESSION_ID=" + members["boss"].current_session,
                   "--env", "HERDR_AGENT_PANE=1", "--no-focus"]
        self.configure_herdr(["workspace", "create", *options], json.dumps({"result": {
            "workspace": {"workspace_id": "w1"}, "root_pane": {"pane_id": "w1:p1"}, "tab": {"tab_id": "w1:t1"}}}))
        self.configure_herdr(["tab", "list"], json.dumps({"result": {"tabs": []}}))
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": []}}))
        environment = {('' + 'SHOWRUNNER_' + 'UNIT'): "prod",
                       "CLAUDE_CODE_SESSION_ID": members["boss"].current_session}
        self.assertEqual(herdr.open_tab("fixture", "boss", "boss", "/repo", environment), "w1:p1")
        self.assertEqual(self.commands()[1:4], [["--session", "fixture", "workspace", "create", *options],
                                                ["--session", "fixture", "tab", "rename", "w1:t1", "boss"],
                                                ["--session", "fixture", "pane", "rename", "w1:p1", "boss"]])
        self.configure_herdr(["workspace", "list"], json.dumps({"result": {"workspaces": [
            {"workspace_id": "w1", "label": "boss"}]}}))
        tab = ["tab", "create", "--workspace", "w1", "--label", "alpha", "--cwd", "/wt", "--env", "HERDR_AGENT_PANE=1", "--no-focus"]
        self.configure_herdr(tab, json.dumps({"result": {"root_pane": {"pane_id": "w1:p2"}}}))
        tabs = [{"tab_id": "w1:t1", "label": "boss", "pane_count": 1, "workspace_id": "w1"},
                {"tab_id": "w1:t2", "label": "alpha", "pane_count": 1, "workspace_id": "w1"}]
        for arguments in (["tab", "list", "--workspace", "w1"], ["tab", "list"]):
            self.configure_herdr(arguments, json.dumps({"result": {"tabs": tabs}}))
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
            {"pane_id": f"w1:p{index}", "tab_id": f"w1:t{index}",
             "workspace_id": "w1", "agent_session": {"value": members[name].current_session}}
            for index, name in enumerate(("boss", "alpha"), 1)]}}))
        self.enterContext(fake_unit_host.private_process_registry())
        for index, name in enumerate(("boss", "alpha"), 1):
            pid = 992000 + index
            fake_unit_host.process(os.environ, pid, 1, ["claude"], {})
            registry = sessions.sessions_dir() / f"{pid}.json"
            registry.parent.mkdir(parents=True, exist_ok=True)
            _ = registry.write_text(json.dumps({"pid": pid, "procStart": "1", "name": name,
                "sessionId": members[name].current_session, "updatedAt": 1, "messagingSocketPath": ""}))
            self.configure_herdr(["pane", "process-info", "--pane", f"w1:p{index}"], json.dumps({"result": {
                "process_info": {"shell_pid": 990000 + index, "foreground_process_group_id": pid,
                    "foreground_processes": [{"pid": pid, "name": "claude", "argv": ["claude"]}]}}}))
        self.assertEqual(herdr.open_tab("fixture", "boss", "alpha", "/wt", {}), "w1:p2")
        self.assertEqual([command[2:] for command in self.commands()[-9:]], [
            ["pane", "process-info", "--pane", "w1:p1"], ["pane", "process-info", "--pane", "w1:p2"],
            tab, ["pane", "rename", "w1:p2", "alpha"], ["tab", "list", "--workspace", "w1"], ["pane", "list"],
            ["workspace", "list"], ["tab", "list"], ["pane", "list"]])
        saved = herdr.saved_layout("fixture")
        self.assertEqual([(space["name"], [tab["staff_id"] for tab in space["tabs"]]) for space in saved["workspaces"]],
                         [("boss", layout_row_ids(["boss", "alpha"]))])

        with self.subTest(launch="one client before either agent starts"):
            world = LayoutHerdr()
            with (layout_codex_launch(Path.home()) as configured,
                  patch.object(world, "assign_session", return_value=None),
                  patch.object(world, "run_in_pane"),
                  patch.object(herdr, "start_agent", return_value=herdr.PromptSubmissionNotRequired())):
                for title in ("boss", "alpha"):
                    _ = herdr.launch_prepared_agent("fixture", herdr.NewTab("boss", title),
                        herdr.PreparedAgentEnvironment(self.root, {}), "codex", [],
                        herdr.NoOpeningPrompt(), 5000, agent=title, client=world, configured=configured)
            self.assertEqual(world.layout(), [("boss", ["boss", "alpha"])])

    def test_new_tab_and_split_keep_the_terminal_environment(self) -> None:
        environment = {"TERM": "dumb", "COLORTERM": "", "KEPT_SETTING": "kept"}
        tab = ["workspace", "create", "--label", "workers", "--cwd", str(self.root),
               "--env", "KEPT_SETTING=kept", "--env", "HERDR_AGENT_PANE=1", "--no-focus"]
        self.configure_herdr(tab, json.dumps({"result": {
            "workspace": {"workspace_id": "w1"}, "root_pane": {"pane_id": "w1:p1"}, "tab": {"tab_id": "w1:t1"}}}))
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": []}}))
        self.assertEqual(self.herdr.open_tab("workers", "parent", str(self.root), environment), "w1:p1")
        split = ["pane", "split", "w1:p1", "--direction", "right", "--ratio", "0.3",
                 "--cwd", str(self.root), "--no-focus", "--env", "KEPT_SETTING=kept",
                 "--env", f"PYTHONPATH={PANE_STARTUP}", "--env", "HERDR_AGENT_PANE=1"]
        self.configure_herdr(split, json.dumps({"result": {"pane": {"pane_id": "w1:p2"}}}))
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
            {"pane_id": "w1:p2", "terminal_id": "terminal-one", "workspace_id": "w1"}]}}))
        self.configure_claude_start("w1:p2", "worker")
        launched = herdr.launch_prepared_agent("fixture", herdr.SplitPane("w1:p1", "right", 0.3, "worker"),
            herdr.PreparedAgentEnvironment(self.root, environment), "claude", [],
            herdr.NoOpeningPrompt(), 5000, agent="worker")
        self.assertEqual(launched.pane, "w1:p2")
        self.assertIsInstance(launched.outcome, herdr.PromptSubmissionNotRequired)
        creations = [command[2:] for command in self.commands()
                     if command[2:4] in (["workspace", "create"], ["pane", "split"])]
        self.assertEqual(creations, [tab, split])

    def test_existing_pane_launch_neither_exports_nor_unsets_terminal_names(self) -> None:
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
            {"pane_id": "w1:p1", "workspace_id": "w1", "terminal_id": "terminal-one"}]}}))
        self.configure_claude_start("w1:p1", "worker")
        prepared = herdr.PreparedAgentEnvironment(self.root,
            {"TERM": "dumb", "COLORTERM": "", "KEPT_SETTING": "kept"},
            frozenset({"TERM", "COLORTERM", "REMOVED_SETTING"}))
        write_script = herdr._launch_script_file  # pyright: ignore[reportPrivateUsage]
        sourced: list[str] = []

        def keep_text(script: str) -> Path:
            path = write_script(script)
            sourced.append(path.read_text(encoding="utf-8"))
            return path

        with patch.object(herdr, "_launch_script_file", side_effect=keep_text):
            launched = herdr.launch_prepared_agent("fixture", herdr.ExistingPane("w1:p1", "terminal-one"),
                prepared, "claude", [], herdr.NoOpeningPrompt(), 5000, agent="worker")
        self.assertIsInstance(launched.outcome, herdr.PromptSubmissionNotRequired)
        _command, = [command for command in self.commands()
                     if command[2:4] == ["pane", "run"] and split_scope_preamble(command[5])[1].startswith(". ")]
        script, = sourced
        exports = shlex.split(script.split(" && export ", 1)[1])
        removals = shlex.split(script.rsplit("unset ", 1)[1].split(" && export ", 1)[0])
        self.assertIn("KEPT_SETTING=kept", exports)
        self.assertIn("HERDR_AGENT_PANE=1", exports)
        self.assertIn("REMOVED_SETTING", removals)
        self.assertFalse(any(value.split("=", 1)[0] in {"TERM", "COLORTERM"} for value in exports))
        self.assertNotIn("TERM", removals)
        self.assertNotIn("COLORTERM", removals)

    def test_launch_leaves_the_script_for_the_shell_to_remove(self) -> None:
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
            {"pane_id": "w1:p1", "workspace_id": "w1", "terminal_id": "terminal-one"}]}}))
        self.configure_claude_start("w1:p1", "worker")
        write_script = herdr._launch_script_file  # pyright: ignore[reportPrivateUsage]
        written: list[Path] = []

        def keep_path(script: str) -> Path:
            written.append(write_script(script))
            return written[-1]

        with patch.object(herdr, "_launch_script_file", side_effect=keep_path):
            _ = herdr.launch_prepared_agent("fixture", herdr.ExistingPane("w1:p1", "terminal-one"),
                herdr.PreparedAgentEnvironment(self.root, {}), "claude", [], herdr.NoOpeningPrompt(), 5000, agent="worker")
        path, = written
        self.addCleanup(path.unlink, missing_ok=True)
        # List 3003: a start can fail before the shell reads the script; the first script line removes it.
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_text(encoding="utf-8").splitlines()[0], f"rm -f -- {shlex.quote(str(path))}")

    def test_child_environment_keeps_term(self) -> None:
        child = pane_reader.child_environment({"TERM": "dumb", "COLORTERM": "", "KEPT_SETTING": "kept"})
        self.assertEqual(child, {"TERM": "dumb", "COLORTERM": "", "KEPT_SETTING": "kept"})

    def test_fake_refuses_workspace_labels_before_reading_responses(self) -> None:
        self.responses_path.unlink()
        for workspace in ("sdlc", "wlower", "w", "wD-label"):
            for command in (["tab", "list"], ["pane", "move", "w1:p2", "--new-tab"]):
                with self.subTest(workspace=workspace, command=command):
                    result = self.run_fake([str(self.fake), "--session", "fixture", *command, "--workspace", workspace])
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stdout, "")
                    self.assertEqual(pane_reader.decode_object(result.stderr, "workspace error"), {
                        "error": {"code": "workspace_not_found", "message": f"workspace {workspace} not found"},
                        "id": "cli:tab:list",
                    })

    def test_fake_replays_responses_for_workspace_ids(self) -> None:
        for workspace in ("wD", "wH", "w12A"):
            with self.subTest(workspace=workspace):
                command = ["tab", "list", "--workspace", workspace]
                self.configure_herdr(command, "workspace tabs")
                result = self.run_fake([str(self.fake), "--session", "fixture", *command])
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "workspace tabs", ""))


    def test_order_tabs_preserves_split_ids_and_moves_only_tabs_out_of_place(self) -> None:
        self.enterContext(fake_unit_host.private_process_registry())
        _ = unit_membership("boss", "zulu")
        cases = [(("boss", "delta", "alpha"), -1, False, ["boss", "alpha", "delta"], "alpha", 1),
                 (("boss", "zed", "alpha"), 0, False, ["boss", "boss", "alpha", "zed"], "alpha", 1),
                 (("boss", "zed", "alpha"), 2, False, ["boss", "alpha", "alpha", "zed"], "alpha", 1),
                 (("boss", "alpha", "zed"), -1, False, ["boss", "alpha", "zed"], "", 0),
                 *(( ("boss", "zulu", "zebra", "apple"), 1, reverse,
                    ["boss", "zulu", "zulu", "apple", "zebra"], "apple", 2) for reverse in (False, True))]
        cases.append((("boss", "zulu", "zebra", "apple"), -1, False,
                      ["zulu", "boss", "apple", "zebra"], "apple", 2))
        for case, (titles, split, reverse, expected, moved_title, position) in enumerate(cases):
            with self.subTest(titles=titles, split=split, reverse=reverse):
                client = LayoutHerdr()
                client.spaces = [("w1", "boss"), ("w2", "other")]
                for title in titles:
                    _ = client.add_tab("w1", title)
                by_title = {pane["label"]: pane for pane in client.tabs}
                if case == len(cases) - 1:
                    by_title["boss"]["label"], by_title["zulu"]["label"] = "zulu", "boss"
                if split >= 0:
                    client.tabs.insert(split if reverse else split + 1, {**client.tabs[split], "pane_id": "split-pane"})
                before = {pane["pane_id"]: pane["tab_id"] for pane in client.tabs}
                processes = [herdr.HerdrProcess(991004, herdr.HerdrPlace("fixture", by_title["zulu"]["pane_id"]),
                    {('' + 'SHOWRUNNER_' + 'UNIT'): "boss", ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "zulu"}, "claude", "/repo")] if "zulu" in by_title else []
                with patch.object(herdr, "herdr_processes", return_value=processes):
                    moved = client.order_tabs("w1", herdr.SavedLayout(at=0.0, workspaces=[]))
                self.assertEqual(client.layout(), [("boss", expected), ("other", [])])
                self.assertEqual({pane["pane_id"]: pane["tab_id"] for pane in client.tabs}, before)
                self.assertEqual(moved, {pane: pane for pane, tab in before.items()
                                         if moved_title and tab == by_title[moved_title]["tab_id"]})
                self.assertEqual(client.commands, [("tab.move", by_title[moved_title]["tab_id"], str(position))] if moved_title else [])

    def test_retitle_names_the_pane_and_tab_then_orders_only_on_a_change(self) -> None:
        self.configure_herdr(["tab", "list"], json.dumps({"result": {"tabs": [
            {"tab_id": "w1:t1", "label": "boss"}, {"tab_id": "w1:t2", "label": "old-name"}]}}))
        for label, changed in (("old-name", True), ("new-name", False)):
            with self.subTest(label=label):
                self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
                    {"pane_id": "w1:p2", "tab_id": "w1:t2", "workspace_id": "w1", "label": label}]}}))
                if not changed:
                    self.configure_herdr(["tab", "list"], json.dumps({"result": {"tabs": [
                        {"tab_id": "w1:t2", "label": "new-name"}]}}))
                self.log.unlink(missing_ok=True)
                with patch.object(herdr.Herdr, "order_tabs", return_value={}) as ordered:
                    self.assertEqual(herdr.Herdr("fixture").retitle("w1:p2", "new-name", tab=True), changed)
                acted = [command[2:] for command in self.commands() if command[3:4] == ["rename"]]
                self.assertEqual(acted, [["pane", "rename", "w1:p2", "new-name"], ["tab", "rename", "w1:t2", "new-name"]]
                                 if changed else [])
                self.assertEqual(ordered.call_args_list, [call("w1", herdr.SavedLayout(at=0.0, workspaces=[]))] if changed else [])

    def test_focus_workspace_targets_the_named_session_and_reports_refusal(self) -> None:
        self.herdr.focus_workspace("w3")
        self.assertEqual(self.commands(), [["--session", "fixture", "workspace", "focus", "w3"]])
        self.configure_herdr(["workspace", "focus", "w3"], code=1, stderr="workspace no longer exists")
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "workspace no longer exists"):
            self.herdr.focus_workspace("w3")

    def test_startup_cleanup_closes_only_the_untouched_home_shell_and_preserves_the_restored_workspace(self) -> None:
        shells = [startup_shell(name) for name in ("w1", "w2", "w3")]
        for name in ("w1", "w2", "w3"):
            self.configure_startup_shell(name + ":p1")
        workspaces = [workspace for workspace, _ in shells]
        panes = [pane for _, pane in shells]
        self.configure_herdr(["workspace", "list"], json.dumps({"result": {"workspaces": workspaces}}))
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": panes}}))
        self.herdr.close_startup_workspaces("w2")
        self.assertEqual(self.commands(), [
            ["--session", "fixture", "workspace", "list"],
            ["--session", "fixture", "workspace", "list"],
            ["--session", "fixture", "pane", "list"],
            ["--session", "fixture", "pane", "process-info", "--pane", "w1:p1"],
            ["--session", "fixture", "workspace", "close", "w1"],
            ["--session", "fixture", "workspace", "list"],
            ["--session", "fixture", "pane", "list"],
            ["--session", "fixture", "pane", "process-info", "--pane", "w3:p1"],
            ["--session", "fixture", "workspace", "close", "w3"]])

    def test_startup_cleanup_closes_the_shell_from_the_captured_mac_list_entries(self) -> None:
        workspace = pane_reader.decode_object(STARTUP_WORKSPACE_JSON, "captured startup workspace")
        pane = pane_reader.decode_object(STARTUP_PANE_JSON, "captured startup pane")
        self.configure_startup_shell("wG:p1")
        self.configure_herdr(["workspace", "list"], json.dumps({"result": {"workspaces": [workspace]}}))
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [pane]}}))
        with (patch.object(pane_reader, "run_program", side_effect=self.run_fake),
              patch.object(Path, "home", return_value=Path("/Users/natemccoy"))):
            self.herdr.close_startup_workspaces("w2")
        self.assertEqual(self.commands()[-1], ["--session", "fixture", "workspace", "close", "wG"])

    def test_startup_cleanup_preserves_workspace_changed_while_another_workspace_closes(self) -> None:
        for change in ("typed input", "renamed workspace", "removed workspace"):
            with self.subTest(change=change):
                self.log.unlink(missing_ok=True)
                shells = [startup_shell(name) for name in ("w1", "w2", "w3")]
                for name in ("w1", "w2", "w3"):
                    self.configure_startup_shell(name + ":p1")
                workspaces = [workspace for workspace, _ in shells]
                panes = [pane for _, pane in shells]
                self.configure_herdr(["workspace", "list"], json.dumps({"result": {"workspaces": workspaces}}))
                self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": panes}}))
                def close_then_change(argv: list[str], timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
                    result = self.run_fake(argv, timeout)
                    if argv[1:] == ["--session", "fixture", "workspace", "close", "w1"]:
                        if change == "typed input":
                            self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
                                {**pane, "revision": 1} if pane["pane_id"] == "w3:p1" else pane for pane in panes]}}))
                        else:
                            remaining = [workspace for workspace in workspaces if workspace["workspace_id"] != "w1"
                                         and (change != "removed workspace" or workspace["workspace_id"] != "w3")]
                            self.configure_herdr(["workspace", "list"], json.dumps({"result": {"workspaces": [
                                {**workspace, "label": "my shell"} if workspace["workspace_id"] == "w3" else workspace
                                for workspace in remaining]}}))
                    return result
                with patch.object(pane_reader, "run_program", side_effect=close_then_change):
                    self.herdr.close_startup_workspaces("w2")
                self.assertEqual([command for command in self.commands() if command[2:4] == ["workspace", "close"]],
                                 [["--session", "fixture", "workspace", "close", "w1"]])

    def test_promptless_start_only_clears_the_shell_before_launch(self) -> None:
        pane = "pane-1"
        for terminal in ({"terminal_id": "terminal-one"}, {}):
            with self.subTest(agent_terminal=terminal):
                self.log.unlink(missing_ok=True)
                self.configure_claude_start(pane, "worker")
                self.configure_herdr(["agent", "get", pane], json.dumps({"result": {"agent": {
                    "agent": "claude", "agent_status": "idle", **terminal}}}))
                outcome = self.herdr.start_agent("worker", pane, "claude", ["-n", "solo"], herdr.NoOpeningPrompt(), 90_000)
                self.assertEqual(outcome, herdr.PromptSubmissionNotRequired())
                invocation, = self.claude_start_invocations(pane)
                self.assertEqual(invocation, [str(Path(herdr.nix_env.__file__).resolve()), "exec-claude",
                                            "--prepared", "--", "claude", "-n", "solo"])
                self.assertIn(["--session", "fixture", "agent", "rename", pane, "worker"], self.commands())
                commands = self.commands()
                inputs = [command[2:] for command in commands
                          if command[2:4] in (["agent", "prompt"], ["pane", "send-keys"], ["pane", "send-text"])]
                self.assertEqual(inputs, [["pane", "send-keys", pane, "ctrl+g"]])
                clear = commands.index(["--session", "fixture", *inputs[0]])
                launch = next(i for i, command in enumerate(commands) if command[2:5] == ["pane", "run", pane])
                self.assertLess(clear, launch)

    def test_valid_name_starts_and_stops_its_exact_unit(self) -> None:
        self.configure(["--session", "a-b", "status", "server"], "status: stopped")
        _ = herdr.start_server("a-b", 0)
        herdr.stop_session("a-b")
        commands = self.commands()
        self.assertIn(self.server_creation("a-b"), commands)
        self.assertIn(["--user", "stop", "herdr-a-b.service"], commands)
        self.assertTrue(all("herdr-a b" not in part for command in commands for part in command))

    def test_attached_clients_count_only_interactive_clients_for_the_session(self) -> None:
        clients = [["herdr", "session", "attach", "fixture"], ["herdr", "--session", "fixture"],
                   ["herdr", "--session=fixture"], ["herdr", "--session", "other", "session", "attach", "fixture"],
                   ["herdr", "--session", "fixture", "client"]]
        excluded = [["herdr", "--session", "fixture", *command] for command in (
            ["server"], ["pane", "read", "p1"], ["agent", "list"], ["status"],
            ["status", "server"], ["workspace", "create"], ["session", "list"], ["--help"], ["--version"],
        )]
        excluded.extend([["herdr", "session", "attach", "other"], ["herdr", "--session", "other"],
                         ["echo", "herdr", "session", "attach", "fixture"]])
        for pid, argv in enumerate(clients + excluded, 100):
            _ = self.process(pid, 1, argv, {})
        self.assertEqual(herdr.attached_clients("fixture"), herdr.ClientsAttached(5))
        self.assertEqual(herdr.attached_clients("missing"), herdr.NoClientAttached())

    def test_attached_clients_handle_default_unreadable_and_vanished_processes(self) -> None:
        vanished = self.process(10, 1, ["herdr"], {})
        vanished.joinpath("cmdline").unlink()
        _ = self.process(11, 1, ["herdr"], {})
        self.assertEqual(herdr.attached_clients("default"), herdr.ClientsAttached(1))
        with patch.dict(os.environ, {"HERDR_PROC": str(self.root / "missing")}):
            self.assertIsInstance(herdr.attached_clients("default"), herdr.ClientsUnreadable)
        vanished.joinpath("cmdline").mkdir()
        self.assertIsInstance(herdr.attached_clients("default"), herdr.ClientsUnreadable)

    def test_attached_clients_skip_vanished_clients_but_report_permission_errors(self) -> None:
        disappearing = self.process(10, 1, ["herdr"], {"HERDR_SESSION": "writing"})
        _ = self.process(11, 1, ["herdr"], {"HERDR_SESSION": "writing"})
        original = Path.read_bytes
        for field in ("cmdline", "environ"):
            for failure in (FileNotFoundError, ProcessLookupError, PermissionError):
                with self.subTest(field=field, failure=failure.__name__):
                    def read(path: Path) -> bytes:
                        if path == disappearing / field:
                            raise failure("client process read")
                        return original(path)

                    with patch.object(Path, "read_bytes", read):
                        result = herdr.attached_clients("writing")
                    if failure is PermissionError:
                        self.assertEqual(result, herdr.ClientsUnreadable("client process read"))
                    else:
                        self.assertEqual(result, herdr.ClientsAttached(1))

    def test_bare_client_uses_environment_session_but_explicit_argv_wins(self) -> None:
        _ = self.process(10, 1, ["herdr"], {"HERDR_SESSION": "writing"})
        _ = self.process(11, 1, ["herdr", "--session", "other"], {"HERDR_SESSION": "writing"})
        excluded = [self.process(pid, 1, arguments, {"HERDR_SESSION": "writing"})
                    for pid, arguments in enumerate((["herdr", "server"], ["herdr", "agent", "list"],
                                                     ["claude"]), 20)]
        original = Path.read_bytes

        def read(path: Path) -> bytes:
            if path.name == "environ" and path.parent in excluded:
                raise AssertionError("non-client environment was opened")
            return original(path)

        with patch.object(Path, "read_bytes", read):
            self.assertEqual(herdr.attached_clients("writing"), herdr.ClientsAttached(1))
            self.assertEqual(herdr.attached_clients("other"), herdr.ClientsAttached(1))
            self.assertEqual(herdr.attached_clients("default"), herdr.NoClientAttached())

    def test_process_discovery_reads_environ_only_under_socket_owned_servers(self) -> None:
        server = self.process(10, 1, ["handoff-server"], {})
        self.unix_socket(self.root / "config/herdr/sessions/fixture/herdr.sock", 100)
        self.socket_fd(server, 100)
        _ = self.process(11, 10, ["zsh"], {})
        _ = self.process(12, 11, ["claude"], {"HERDR_PANE_ID": "p1"})
        unrelated = self.process(20, 1, ["claude"], {"HERDR_PANE_ID": "p2"})
        _ = (server / "cgroup").write_text("0::/user.slice/app.slice/herdr-fixture.service\n")
        _ = (unrelated / "cgroup").write_text("0::/user.slice/app.slice/herdr-other.service\n")
        original = Path.read_bytes
        opened: list[Path] = []

        def read(path: Path) -> bytes:
            opened.append(path)
            if path == unrelated / "environ":
                raise AssertionError("unrelated environment was opened")
            return original(path)

        with patch.object(Path, "read_bytes", read):
            rows = herdr.herdr_processes()
        self.assertEqual([(row.pid, row.place) for row in rows], [(12, herdr.HerdrPlace("fixture", "p1"))])
        self.assertIn(self.proc / "12/environ", opened)
        self.assertNotIn(server / "environ", opened)

    def test_placement_filter_ignores_pids_that_exit_before_handoff(self) -> None:
        server = self.process(30, 1, ["herdr", "server"], {})
        self.unix_socket(self.root / "config/herdr/sessions/writing/herdr.sock", 100)
        self.socket_fd(server, 100)
        _ = self.process(11, 30, ["codex"], {"HERDR_PANE_ID": "w1:p1"})
        self.configure(["--session", "writing", "pane", "list"],
                       json.dumps({"result": {"panes": [{"pane_id": "w1:p1"}]}}))

        other_server = self.process(40, 1, ["herdr", "server"], {})
        self.unix_socket(self.root / "config/herdr/sessions/other/herdr.sock", 101)
        self.socket_fd(other_server, 101)
        orphan = self.process(41, 1, ["sh"], {})
        for process in (other_server, orphan):
            _ = (process / "cgroup").write_text("0::/user.slice/session-7.scope\n")
        # PID 13 has a stat record but its cgroup read fails after exit.
        _ = self.process(13, 1, ["codex"], {"HERDR_PANE_ID": "w1:p2"})
        (self.proc / "12").mkdir()

        self.assertEqual(pane_reader.herdr_places({11, 12, 13, 99}).placements, {11: herdr.HerdrPlace("writing", "w1:p1")})
        pane_lists = [command for command in self.commands() if command[2:4] == ["pane", "list"]]
        self.assertEqual(pane_lists, [["--session", "writing", "pane", "list"]])

    def test_handoff_survivors_keep_their_unit_after_reparenting(self) -> None:
        self.configure(["--session", "writing", "pane", "list"],
                       json.dumps({"result": {"panes": [{"pane_id": "p1"}]}}))
        identity = fixture_runtime_id("handoff-director")
        server = self.process(30, 1, ["herdr", "server", "--handoff-import", "/fixture/import", "token"], {})
        self.unix_socket(self.root / "config/herdr/sessions/writing/herdr.sock", 100)
        self.socket_fd(server, 100)
        shell = self.process(11, 1, ["zsh"], {"HERDR_PANE_ID": "p1"})
        claude = self.process(12, 11, ["claude"], {"HERDR_PANE_ID": "p1", "HERDR_SESSION": "stale",
                              "CLAUDE_CODE_SESSION_ID": identity})
        _ = self.process(5, 1, ["subreaper"], {})
        # setsid in the replacement does not change these inherited memberships.
        for membership in ("0::", "1:name=systemd:"):
            for process in (server, shell):
                _ = (process / "cgroup").write_text(f"{membership}/user.slice/app.slice/herdr-writing.service\n")
            _ = (claude / "cgroup").write_text(f"{membership}/user.slice/app.slice/herdr-writing.service/agents\n")
            for parent in (1, 5):
                _ = (shell / "stat").write_text(f"11 (zsh) S {parent} 0 0\n")
                with self.subTest(orphan_parent=parent, membership=membership):
                    rows = herdr.herdr_processes()
                    self.assertEqual({row.pid: row.place for row in rows},
                                     {11: herdr.HerdrPlace("writing", "p1"), 12: herdr.HerdrPlace("writing", "p1")})
                    self.assertEqual(next(row.marks for row in rows if row.pid == 12),
                                     {"CLAUDE_CODE_SESSION_ID": identity})
                    self.assertEqual(pane_reader.herdr_place_of(12), herdr.HerdrPlace("writing", "p1"))
                    self.assertEqual(pane_reader.herdr_places().placements, {row.pid: row.place for row in rows})

    def test_shared_scope_handoff_uses_preserved_shells_without_reading_unrelated_environments(self) -> None:
        identity = fixture_runtime_id("handoff-director")
        servers = [self.process(pid, 1, ["herdr", "server"], {}) for pid in (30, 40)]
        for server, name in zip(servers, ("writing", "other")):
            self.unix_socket(self.root / f"config/herdr/sessions/{name}/herdr.sock", int(server.name))
            self.socket_fd(server, int(server.name))
        shell = self.process(11, 1, ["zsh"], {"HERDR_PANE_ID": "w1:p1"})
        claude = self.process(12, 11, ["claude"], {"HERDR_PANE_ID": "w1:p1", "HERDR_SESSION": "stale",
                              "CLAUDE_CODE_SESSION_ID": identity})
        other_shell = self.process(21, 1, ["zsh"], {"HERDR_PANE_ID": "w1:p1"})
        unrelated = self.process(20, 1, ["unrelated"], {"HERDR_PANE_ID": "w1:p1"})
        _ = self.process(5, 1, ["subreaper"], {})
        for name, pid in (("writing", 11), ("other", 21)):
            self.configure(["--session", name, "pane", "list"],
                           json.dumps({"result": {"panes": [{"pane_id": "w1:p1"}]}}))
            self.configure(["--session", name, "pane", "process-info", "--pane", "w1:p1"],
                           json.dumps({"result": {"process_info": {"shell_pid": pid}}}))
        original = Path.read_bytes

        def read(path: Path) -> bytes:
            if path.name == "environ" and path.parent in (*servers, unrelated, self.proc / "5"):
                raise AssertionError("unrelated environment was opened")
            return original(path)

        for membership in ("0::", "1:name=systemd:"):
            for process in (*servers, shell, claude, other_shell, unrelated):
                _ = (process / "cgroup").write_text(f"{membership}/user.slice/session-7.scope\n")
            for parent in (1, 5):
                _ = (shell / "stat").write_text(f"11 (zsh) S {parent} 0 0\n")
                with self.subTest(parent=parent, membership=membership), patch.object(Path, "read_bytes", read):
                    rows = herdr.herdr_processes()
                    self.assertEqual({row.pid: row.place for row in rows}, {
                        11: herdr.HerdrPlace("writing", "w1:p1"),
                        12: herdr.HerdrPlace("writing", "w1:p1"),
                        21: herdr.HerdrPlace("other", "w1:p1"),
                    })
                    self.assertEqual(next(row.marks for row in rows if row.pid == 12),
                                     {"CLAUDE_CODE_SESSION_ID": identity})
                    self.assertEqual(pane_reader.herdr_place_of(12), herdr.HerdrPlace("writing", "w1:p1"))
                    self.assertEqual(pane_reader.herdr_places().placements, {row.pid: row.place for row in rows})

    def test_handoff_survivors_in_pane_scopes_keep_their_unit_server(self) -> None:
        server = self.process(30, 1, ["herdr", "server", "--handoff-import", "/fixture/import", "token"], {})
        self.unix_socket(self.root / "config/herdr/sessions/writing/herdr.sock", 100)
        self.socket_fd(server, 100)
        shell = self.process(11, 1, ["zsh"], {"HERDR_PANE_ID": "w1:p1"})
        claude = self.process(12, 11, ["claude"], {"HERDR_PANE_ID": "w1:p1", "HERDR_SESSION": "stale"})
        # A pane process whose parent exited: only its scope still names the pane.
        daemon = self.process(13, 1, ["daemon"], {"HERDR_PANE_ID": "w1:p1"})
        unrelated = self.process(20, 1, ["claude"], {"HERDR_PANE_ID": "w1:p1"})
        _ = self.process(5, 1, ["subreaper"], {})
        self.configure(["--session", "writing", "pane", "list"],
                       json.dumps({"result": {"panes": [{"pane_id": "w1:p1"}]}}))
        self.configure(["--session", "writing", "pane", "process-info", "--pane", "w1:p1"],
                       json.dumps({"result": {"process_info": {"shell_pid": 11}}}))
        slice_path = "/user.slice/user-1000.slice/user@1000.service/app.slice"
        expected = {pid: herdr.HerdrPlace("writing", "w1:p1") for pid in (11, 12, 13)}
        for membership in ("0::", "1:name=systemd:"):
            _ = (server / "cgroup").write_text(f"{membership}{slice_path}/herdr-writing.service\n")
            for process in (shell, claude, daemon):
                _ = (process / "cgroup").write_text(f"{membership}{slice_path}/{agents_slice()}/run-p11.scope\n")
            _ = (unrelated / "cgroup").write_text(f"{membership}{slice_path}/{agents_slice()}/run-p20.scope\n")
            for parent in (1, 5):
                _ = (shell / "stat").write_text(f"11 (zsh) S {parent} 0 0\n")
                with self.subTest(orphan_parent=parent, membership=membership):
                    rows = herdr.herdr_processes()
                    self.assertEqual({row.pid: row.place for row in rows}, expected)
                    self.assertEqual(pane_reader.herdr_place_of(13), herdr.HerdrPlace("writing", "w1:p1"))
                    self.assertEqual(pane_reader.herdr_places().placements, expected)
                    self.assertEqual(pane_reader.herdr_places({13}).placements, {13: expected[13]})
            # Without a handoff the parent walk explains the scope; one live read verifies its pane.
            _ = (shell / "stat").write_text("11 (zsh) S 30 0 0\n")
            _ = (unrelated / "cgroup").write_text(f"{membership}/user.slice/session-7.scope\n")
            self.log.unlink(missing_ok=True)
            with self.subTest(handoff=False, membership=membership):
                self.assertEqual(pane_reader.herdr_places().placements, expected)
                self.assertEqual([command for command in self.commands() if command[2:4] == ["pane", "list"]],
                                 [["--session", "writing", "pane", "list"]])

    def test_unplaced_candidates_do_not_trigger_handoff_shell_reads(self) -> None:
        server = self.process(30, 1, ["herdr", "server"], {})
        self.unix_socket(self.root / "config/herdr/sessions/writing/herdr.sock", 100)
        self.socket_fd(server, 100)
        _ = self.process(11, 30, ["codex"], {"HERDR_PANE_ID": "w1:p1"})
        outside = self.process(12, 1, ["codex"], {})
        for process in (server, outside):
            _ = (process / "cgroup").write_text("0::/user.slice/session-7.scope\n")
        self.configure(["--session", "writing", "pane", "list"],
                       json.dumps({"result": {"panes": [{"pane_id": "w1:p1"}]}}))
        with patch.object(pane_reader, "_pane_shell_pids", side_effect=AssertionError("no handoff search")):
            observed = pane_reader.herdr_places({11, 12}, include_unplaced=True)
        self.assertEqual(observed.placements, {11: herdr.HerdrPlace("writing", "w1:p1"), 12: pane_reader.NotInHerdr()})

    def test_process_sessions_without_scope_reads_does_not_read_the_agent_slice(self) -> None:
        server = self.process(30, 1, ["herdr", "server"], {})
        shell = self.process(11, 30, ["zsh"], {})
        with patch.object(pane_reader, "agents_slice", side_effect=AssertionError("no scope read")) as setting:
            self.assertEqual(pane_reader.process_sessions([server, shell], {30: "writing"}),
                             {11: "writing"})
        setting.assert_not_called()

    def test_process_sessions_reads_the_agent_slice_once_for_multiple_pane_scopes(self) -> None:
        server = self.process(30, 1, ["herdr", "server"], {})
        shell = self.process(11, 30, ["zsh"], {})
        claude = self.process(12, 11, ["claude"], {})
        survivor = self.process(13, 1, ["daemon"], {})
        unrelated = self.process(20, 1, ["unrelated"], {})
        _ = (server / "cgroup").write_text("0::/app.slice/herdr-writing.service\n")
        for process in (shell, claude, survivor):
            _ = (process / "cgroup").write_text("0::/app.slice/app-agents.slice/run-p11.scope\n")
        _ = (unrelated / "cgroup").write_text("0::/app.slice/app-agents.slice/run-p20.scope\n")
        with (patch.object(pane_reader, "agents_slice", return_value="app-agents.slice") as setting,
              patch.object(pane_reader, "_pane_shell_pids", return_value=[11])):
            self.assertEqual(pane_reader.process_sessions([server, shell, claude, survivor, unrelated], {30: "writing"}),
                             {11: "writing", 12: "writing", 13: "writing"})
        setting.assert_called_once_with()

    def test_server_start_gives_each_pane_shell_a_scope_through_the_wrapper(self) -> None:
        real = self.root / "bin/zsh"
        real.parent.mkdir()
        _ = real.write_text("#!/bin/sh\n")
        real.chmod(0o755)
        for state in ("", str(self.root / "state")):
            with self.subTest(state=state), patch.dict(os.environ, {"SHELL": str(real), "XDG_STATE_HOME": state}):
                self.log.unlink(missing_ok=True)
                self.configure_herdr(["status", "server"], "status: stopped\n")
                _ = herdr.start_server("fixture", 0)
                wrapper = Path(state or self.root / "home/.local/state") / "herdr/pane-shell"
                creation = [*self.server_creation()[:9], f"--setenv=SHELL={wrapper}",
                            f"--setenv=HERDR_PANE_SHELL={real}", *self.server_creation()[11:]]
                self.assertEqual(self.commands()[-2:], [scope_probe(), creation])
                self.assertEqual(wrapper.stat().st_mode & 0o777, 0o755)
                self.assertEqual(wrapper.read_text(), "\n".join([
                    "#!/bin/sh",
                    "real=${HERDR_PANE_SHELL:-/bin/sh}",
                    "unset HERDR_PANE_SHELL",
                    "SHELL=$real; export SHELL",
                    f'exec {self.fake} --user --scope --quiet --collect --slice=app-agents.slice {shlex.join(agent_memory_properties())} -- "$real" "$@"',
                    "",
                ]))
                self.assertEqual([path.name for path in wrapper.parent.iterdir()], ["pane-shell"])
                self.log.unlink()
                _ = subprocess.run([str(wrapper), "-l"], check=True, env={
                    "HERDR_PANE_SHELL": str(real), "FAKE_HERDR_LOG": str(self.log),
                    "FAKE_HERDR_RESPONSES": str(self.responses_path)})
                self.assertEqual(self.commands(), [["--user", "--scope", "--quiet", "--collect",
                                                    "--slice=app-agents.slice", *agent_memory_properties(), "--",
                                                    str(real), "-l"]])

    def test_agent_slice_changes_apply_to_the_next_wrapper_and_scope_read(self) -> None:
        config = self.root / "configuration"
        config.mkdir()
        _ = (config / "codex_daemon.conf").write_text("agents_slice=app-custom.slice\n" + "".join(
            f"# range: 0..\nagent_memory.{key}=1\n" for key in ("high_gib", "max_gib", "swap_max_gib")))
        with patch.dict(os.environ, {"CONF_DIR": str(config)}):
            self.configure_herdr(["status", "server"], "status: stopped\n")
            _ = herdr.start_server("fixture", 0)
            wrapper = (self.root / "home/.local/state/herdr/pane-shell").read_text()
            self.assertIn("--slice=app-custom.slice", wrapper)
            scope = Path("/app.slice/app-custom.slice/run-p11.scope")
            self.assertEqual(pane_reader.pane_scopes([("0", scope)], agents_slice()), [("0", scope)])

    def test_detached_run_keeps_the_agent_slice_for_wrapper_and_restart(self) -> None:
        wrapper = self.root / "home/.local/state/herdr/pane-shell"
        wrapper.parent.mkdir(parents=True, exist_ok=True)
        _ = wrapper.write_text("old")
        with patch.dict(os.environ, {process_stop.DETACHED_SLICE_ENV: "builds-detached-test.slice"}):
            self.assertEqual(herdr.refresh_pane_shell(), "")
            pane = herdr.ScopedRestartPane.for_agent("worker", "terminal-one", "id", "retry")
            command = pane.command(["codex"])
            with patch.object(os, "execvp") as execute:
                _ = agent_scope.main(command[command.index("run"):])
            args = cast(list[str], execute.call_args.args[1])
            for source, text in (("wrapper", wrapper.read_text()), ("restart", shlex.join(args))):
                with self.subTest(source=source):
                    self.assertIn("--slice=app-agents.slice", text)
                    self.assertNotIn("builds-detached-test.slice", text)

    def test_upkeep_rewrites_an_old_wrapper_with_the_memory_limit(self) -> None:
        wrapper = self.root / "home/.local/state/herdr/pane-shell"
        self.assertEqual(herdr.refresh_pane_shell(), "")
        self.assertFalse(wrapper.exists())
        wrapper.parent.mkdir(parents=True)
        _ = wrapper.write_text("#!/bin/sh\nexec old\n")
        self.assertEqual(herdr.refresh_pane_shell(), "")
        text = wrapper.read_text()
        self.assertIn(shlex.join(agent_memory_properties()), text)
        probes = len(self.commands())
        self.assertEqual(herdr.refresh_pane_shell(), "")
        self.assertEqual(wrapper.read_text(), text)
        self.assertEqual(len(self.commands()), probes)

    def test_pane_shell_falls_back_to_bin_sh(self) -> None:
        plain = self.root / "not-executable"
        _ = plain.write_text("")
        wrapper = self.root / "home/.local/state/herdr/pane-shell"
        for shell in (None, "zsh", str(plain), str(self.root / "missing"), str(wrapper)):
            with self.subTest(shell=shell):
                with patch.dict(os.environ, {} if shell is None else {"SHELL": shell}):
                    self.log.unlink(missing_ok=True)
                    self.configure_herdr(["status", "server"], "status: stopped\n")
                    _ = herdr.start_server("fixture", 0)
                self.assertEqual(self.commands()[-1], self.server_creation())

    def test_server_start_without_pane_scopes_runs_the_plain_shell_and_says_so_once(self) -> None:
        self.configure(scope_probe(), code=1, stderr="Failed to connect to bus\nsecond line\n")
        self.configure_herdr(["status", "server"], "status: stopped\n")
        with redirect_stderr(io.StringIO()) as errors:
            _ = herdr.start_server("fixture", 0)
        self.assertEqual(self.commands()[-2:], [scope_probe(), self.server_creation(scopes=False)])
        self.assertEqual(errors.getvalue().splitlines(), [
            "herdr fixture: pane scopes unavailable, panes stay in the server unit: Failed to connect to bus second line",
            "herdr fixture: server is pending after 0 ms"])
        self.assertFalse((self.root / "home/.local/state/herdr").exists())

    def startup_process(self, pid: int, arguments: list[str]) -> None:
        process = self.process(pid, 10 if pid != 10 else 1, arguments, {})
        fields = ["S", str(10 if pid != 10 else 1), str(pid), "10", "1", "10",
                  *(["0"] * 13), str(pid * 100)]
        _ = (process / "stat").write_text(f"{pid} (pane process) {' '.join(fields)}\n")
        task = process / "task" / str(pid)
        task.mkdir(parents=True)
        _ = (task / "children").write_text("")

    def startup_observation(self, arguments: list[str]) -> str:
        pid = 10 if arguments == ["zsh"] else 11
        foreground_test_support.write_argv(self.proc, pid, arguments)
        return json.dumps({"result": {"process_info": {
            "shell_pid": 10, "foreground_process_group_id": pid,
            "foreground_processes": [{"pid": pid, "name": arguments[0], "argv": arguments}],
        }}})

    def startup_watch(self, clock: StartupClock, ready_after: float, on_wait: Callable[[], None],
                      observation: Callable[[], str]) -> tuple[WaitingAgentCLI, list[tuple[float, float]]]:
        process = WaitingAgentCLI(clock, ready_after, on_wait)
        calls: list[tuple[float, float]] = []

        def run(argv: list[str], timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
            calls.append((clock.elapsed, timeout))
            payload = observation()
            if argv[3:5] == ["agent", "get"]:
                payload = json.dumps({"result": {"agent": {
                    "name": "worker", "agent_status": "unknown", "launch_pending": True,
                }}})
            return subprocess.CompletedProcess(argv, 0, payload, "")

        _ = self.enterContext(patch.object(pane_reader, "run_program", run))
        _ = self.enterContext(patch.object(subprocess, "Popen", return_value=process))
        _ = self.enterContext(patch.object(herdr, "time", SimpleNamespace(monotonic=lambda: clock.elapsed)))
        return process, calls

    def test_claude_start_reports_the_final_trust_error_after_the_pane_exits(self) -> None:
        pane = "pane-1"
        self.configure_claude_start(pane, "worker")
        account = self.root / "private-account"
        account.mkdir()
        target = account / ".claude.json"
        write_text_atomic(target, '{"secret": "private",')
        reason = f"{self.root}: trust anomaly: {target}: JSONDecodeError"

        def launch(_pane: str, command: list[str], **_kwargs: object) -> None:
            with (patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(account)}),
                  patch.object(Path, "cwd", return_value=self.root),
                  patch.object(accounts, "_launch_member", return_value=member_launch.LaunchWithoutStaff()),
                  patch.object(session_folder, "configured_root", return_value=self.root / "missing"),
                  patch.object(os, "execvpe") as start, redirect_stderr(io.StringIO()) as output):
                self.assertEqual(nix_env.main(command[1:]), 1)
            start.assert_not_called()
            self.assertEqual(output.getvalue().strip(), f"nix_env: {reason}")
            raise herdr.AgentExited("fixture", pane)

        client = self.herdr
        with (patch.object(client, "run_in_pane", side_effect=launch),
              patch.object(herdr, "repository_trust_key", return_value=self.root),
              patch.object(nix_env, "caller_claude_program", return_value="/private/claude"),
              redirect_stderr(io.StringIO()) as errors):
            outcome = client.start_agent("worker", pane, "claude", ["--resume", "saved"],
                herdr.NoOpeningPrompt(), 5_000, claude_pane=herdr.ClaudePaneLaunch(
                    session_folder.FolderOwner.UNSTAFFED, "terminal-one"))
        self.assertEqual(outcome, herdr.ClaudeTrustNotWritten(reason))
        self.assertEqual(errors.getvalue().splitlines(), [reason])

    def test_claude_start_reports_exit_before_the_first_agent_observation(self) -> None:
        pane = "pane-1"
        self.configure_startup_shell(pane)
        not_found = json.dumps({"error": {"code": "agent_not_found", "message": "agent is absent"}})
        self.configure_herdr(["agent", "get", "worker"], code=1, stderr=not_found)
        observations: list[float] = []

        def command(argv: list[str], timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
            if argv[3:5] == ["pane", "run"]:
                self.assertEqual(argv[5], pane)
                # The background pane close check follows the marker; the shell here must not start it.
                line, separator, _ = argv[6].rpartition("; (")
                self.assertTrue(separator)
                self.assertIn("exec-claude --prepared --trust-error ", line)
                self.assertIn("--member member-id 'worker name' -- claude --resume saved", line)
                self.assertNotIn("\n", line)
                prefix, suffix = shlex.split(line)[-2:]
                marker = prefix + suffix
                self.assertNotIn(marker, line)
                helper = shlex.quote(str(Path(herdr.nix_env.__file__).resolve()))
                shell = subprocess.run(["/bin/sh", "-c", line.replace(helper, "false", 1)],
                                       capture_output=True, text=True, check=True, timeout=5)
                self.assertEqual(shell.stdout.strip(), marker)
                self.configure_herdr(["pane", "read", pane, "--source", "recent", "--lines", "100"],
                                     line + "\n" + shell.stdout)
            if (argv[3:5] == ["pane", "read"] and "recent" in argv) or argv[3:5] == ["agent", "get"]:
                observations.append(timeout)
            self.assertEqual(argv[1:3], ["--session", "fixture"])
            return self.run_fake(argv, timeout)

        member = session_folder.Member("member-id", "worker name")
        with patch.object(pane_reader, "run_program", side_effect=command), redirect_stderr(io.StringIO()) as errors:
            outcome = self.herdr.start_agent("worker", pane, "claude", ["--resume", "saved"],
                herdr.NoOpeningPrompt(), 5_000, claude_pane=herdr.ClaudePaneLaunch(member, "terminal-one"))
        assert isinstance(outcome, herdr.AgentNotStarted)
        self.assertIn("agent process exited before startup completed", outcome.reason, errors.getvalue())
        self.assertEqual(len(observations), 2)
        self.assertTrue(all(0 < budget <= 0.5 for budget in observations), observations)
        self.assertFalse(any(command[2:4] == ["agent", "start"] for command in self.commands()))

    def test_start_collects_cli_completion_after_a_slow_observation_crosses_deadline(self) -> None:
        clock = StartupClock()

        def observation() -> str:
            clock.elapsed += 1.0
            return self.startup_observation(["zsh"])

        process, calls = self.startup_watch(clock, 0.7, lambda: None, observation)
        result = self.herdr.start_command(["fake-herdr", "agent", "start"], "codex", "pane-1", 0.4)
        self.assertEqual(result.stdout, "CLI completed")
        self.assertFalse(process.killed)
        self.assertGreater(clock.elapsed, 1)
        self.assertTrue(all(timeout <= 0.4 - called_at for called_at, timeout in calls))
        self.assertLess(calls[-1][1], 0.5)

    @process_boundary
    def test_start_does_not_treat_an_unreadable_observation_as_an_exit(self) -> None:
        source = self.fake.read_text().replace(
            '    responses = cast(',
            '    if argv[2:4] == ["agent", "start"]:\n'
            + '        import time\n'
            + '        time.sleep(0.3)\n'
            + '    responses = cast(',
            1,
        )
        _ = self.fake.write_text(source)
        self.configure_herdr(["pane", "process-info", "--pane", "pane-1"], code=1, stderr="unreadable")
        _ = self.herdr.start_agent("worker", "pane-1", "codex", [], herdr.OpeningPrompt("continue"), 90_000,
                                   publication=herdr.LaunchPublicationTiming.AFTER_FORK_CHECKS)
        self.assertTrue(any(command[2:4] == ["pane", "process-info"] for command in self.commands()))
        self.assertEqual(self.commands()[-1], ["--session", "fixture", "agent", "prompt", "pane-1", script_prompt("continue")])

    def test_start_sends_exactly_one_multiline_prompt(self) -> None:
        with (codex_launch_evidence(self.root, ["codex", "-m", "fixture-model"], pane_id="pane-1") as process_info,
              patch.object(pane_reader.HerdrReader, "panes", return_value=[
                  {"pane_id": "pane-1", "session_id": fixture_runtime_id("herdr-codex-launch"), "workspace_id": "w1"}])):
            self.configure_herdr(["pane", "process-info", "--pane", "pane-1"],
                                 json.dumps({"result": process_info}))
            _ = self.herdr.start_agent("worker", "pane-1", "codex", ["-m", "fixture-model"], herdr.OpeningPrompt("opening\nprompt"), 10_000)
        self.assertEqual(self.start_commands(), [
            ["--session", "fixture", "agent", "start", "worker", "--kind", "codex", "--pane", "pane-1", "--timeout", "10000", "--", "--no-daemon", "-m", "fixture-model"],
            ["--session", "fixture", "agent", "prompt", "pane-1", script_prompt("opening\nprompt")],
        ])

        for index, opening in enumerate((herdr.NoOpeningPrompt(), herdr.OpeningPrompt("Explain this repository"))):
            root = self.root / f"starting-{index}"
            client = self.herdr
            with self.subTest(opening=opening):
                with (codex_launch_evidence(root, ["codex"], pane_id="pane-1") as evidence,
                      patch.object(client, "codex_pane_starting", return_value=True),
                      redirect_stderr(io.StringIO()) as notes):
                    pane_reader.json_object(evidence["pane"], "fixture pane")["session_id"] = None
                    self.configure_herdr(["pane", "process-info", "--pane", "pane-1"],
                                         json.dumps({"result": evidence}))
                    outcome = client.start_agent("worker", "pane-1", "codex", [], opening, 10_000)
                self.assertEqual(notes.getvalue(), "")
                if isinstance(opening, herdr.NoOpeningPrompt):
                    self.assertIsInstance(outcome, herdr.PromptSubmissionNotRequired)
                else:
                    self.assertIsInstance(outcome, herdr.PromptNotSubmitted)
                self.assertEqual([command for command in self.start_commands() if command[2:4] == ["agent", "prompt"]], [
                    ["--session", "fixture", "agent", "prompt", "pane-1", script_prompt("opening\nprompt")]])
                self.assertEqual(list((root / "codex-launch-records").glob("*.json")), [])

    def test_claude_start_passes_only_extra_arguments_after_separator(self) -> None:
        pane = "pane-1"
        self.configure_claude_start(pane, "worker")
        _ = self.herdr.start_agent("worker", pane, "claude", ["--resume", "conversation", "--model", "fixture-model"],
                                   herdr.OpeningPrompt("continue"), 10_000)
        invocation, = self.claude_start_invocations(pane)
        self.assertEqual(invocation, [str(Path(herdr.nix_env.__file__).resolve()), "exec-claude", "--prepared",
                                    "--", "claude", "--resume", "conversation", "--model", "fixture-model"])
        self.assertEqual(self.commands()[-1], ["--session", "fixture", "agent", "prompt", pane, script_prompt("continue")])

    def test_module_start_passes_extra_arguments_and_names_the_agent(self) -> None:
        pane = "pane-1"
        self.configure_claude_start(pane, "worker")
        _ = herdr.start_agent("fixture", pane, "claude", ["--resume", "conversation"], herdr.OpeningPrompt("continue"),
                              10_000, agent="worker")
        invocation, = self.claude_start_invocations(pane)
        self.assertEqual(invocation[4:], ["claude", "--resume", "conversation"])
        self.assertEqual(self.commands()[-2:], [
            ["--session", "fixture", "agent", "rename", pane, "worker"],
            ["--session", "fixture", "agent", "prompt", pane, script_prompt("continue")],
        ])

        with self.subTest(rename="failed"):
            self.log.unlink()
            self.configure_herdr(["agent", "rename", pane, "worker"], code=1,
                                 stderr=json.dumps({"error": {"code": "rename_failed", "message": "rename refused"}}))
            with redirect_stderr(io.StringIO()):
                outcome = herdr.start_agent("fixture", pane, "claude", ["--resume", "conversation"],
                                            herdr.OpeningPrompt("continue"), 10_000, agent="worker")
            assert isinstance(outcome, herdr.ClaudeStartupUnconfirmed), outcome
            self.assertIn("rename refused", outcome.reason)
            self.assertEqual(outcome.state, "not_sent")
            self.assertFalse(any(command[2:4] == ["agent", "prompt"] for command in self.commands()))

    def test_agent_names_are_valid_for_method_and_module_launches(self) -> None:
        pane = "7pane-1"
        for label, expected in (("Kept Runner", "kept-runner"), ("7runner", "a-7runner"),
                                ("X" * 40, "x" * 23 + "-bd913ff6"), ("", "a-7pane-1")):
            for module_launch in (False, True):
                with self.subTest(label=label, module_launch=module_launch):
                    self.log.unlink(missing_ok=True)
                    self.configure_claude_start(pane, expected)
                    if module_launch:
                        _ = herdr.start_agent("fixture", pane, "claude", ["--model", "opus"], herdr.OpeningPrompt("continue"),
                                              10_000, agent=label or pane)
                    else:
                        _ = self.herdr.start_agent(label or pane, pane, "claude", ["--model", "opus"],
                                                   herdr.OpeningPrompt("continue"), 10_000)
                    invocation, = self.claude_start_invocations(pane)
                    self.assertEqual(invocation[4:], ["claude", "--model", "opus"])
                    self.assertEqual(self.commands()[-2:], [
                        ["--session", "fixture", "agent", "rename", pane, expected],
                        ["--session", "fixture", "agent", "prompt", pane, script_prompt("continue")],
                    ])

    def test_long_worker_names_start_distinct_agents(self) -> None:
        pane = "pane-1"
        labels = ("claude-build-followups-verify-review4", "claude-build-followups-verify-review5",
                  "claude-build-followups-verify-review6")
        self.configure_claude_start(pane, *(herdr._agent_name(label) for label in labels))  # pyright: ignore[reportPrivateUsage]
        names: list[str] = []
        for label in labels:
            outcome = self.herdr.start_agent(label, pane, "claude", [], herdr.NoOpeningPrompt(), 10_000)
            self.assertIsInstance(outcome, herdr.PromptSubmissionNotRequired)
            names.append(self.commands()[-1][-1])
        self.assertEqual(len(set(names)), 3)
        self.assertTrue(all(len(name) <= 32 for name in names), names)

    def test_worker_server_names_use_the_shared_mapping_and_keep_the_pane_label(self) -> None:
        pane = "w1:p2"
        self.configure_startup_shell(pane)
        prepared = herdr.PreparedAgentEnvironment(self.root, {})
        self.configure_herdr(["pane", "split", "w1:p1", "--direction", "right", "--ratio", "0.3",
            "--cwd", str(self.root), "--no-focus", "--env", f"PYTHONPATH={PANE_STARTUP}", "--env", "HERDR_AGENT_PANE=1"],
            json.dumps({"result": {"pane": {"pane_id": pane}}}))
        for server_name, expected in (("unit-impl", "unit-impl"), ("second-unit-impl", "second-unit-impl"),
                                     ("claude-build-followups-verify-impl", "claude-build-followups--e05490da")):
            with self.subTest(server_name=server_name):
                self.log.unlink(missing_ok=True)
                self.configure_claude_start(pane, expected)
                launched = herdr.launch_prepared_agent("fixture", herdr.SplitPane("w1:p1", "right", 0.3, "impl"),
                    prepared, "claude", [], herdr.NoOpeningPrompt(), 10_000, agent="impl", agent_name=server_name)
                self.assertIsInstance(launched.outcome, herdr.PromptSubmissionNotRequired)
                self.assertIn(["--session", "fixture", "agent", "rename", pane, expected], self.commands())
                self.assertIn(["--session", "fixture", "pane", "rename", pane, "impl"], self.commands())
                self.assertLessEqual(len(expected), 32)

    def test_name_taken_closes_a_new_split_but_keeps_an_existing_pane(self) -> None:
        pane = "w1:p2"
        self.configure_startup_shell(pane)
        prepared = herdr.PreparedAgentEnvironment(self.root, {})
        for destination in (herdr.SplitPane("w1:p1", "right", 0.3, "worker"),
                            herdr.ExistingPane(pane, "terminal-one")):
            with self.subTest(destination=destination):
                self.log.unlink(missing_ok=True)
                self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
                    {"pane_id": pane, "workspace_id": "w1", "terminal_id": "terminal-one"}]}}))
                self.configure_herdr(["pane", "split", "w1:p1", "--direction", "right", "--ratio", "0.3",
                    "--cwd", str(self.root), "--no-focus", "--env", f"PYTHONPATH={PANE_STARTUP}", "--env", "HERDR_AGENT_PANE=1"],
                    json.dumps({"result": {"pane": {"pane_id": pane}}}))
                self.configure_herdr(["agent", "get", "worker"], json.dumps({"result": {
                    "agent": {"pane_id": "elsewhere", "terminal_id": "other-terminal", "agent": "claude"}}}))
                closed_responses = {**self.responses, "--session fixture pane list": {
                    "stdout": json.dumps({"result": {"panes": []}}), "code": 0}}
                self.responses["--session fixture pane close " + pane] = {
                    "stdout": "", "code": 0,
                    "write_files": {str(self.responses_path): json.dumps(closed_responses)}}
                write_text_atomic(self.responses_path, json.dumps(self.responses))
                with redirect_stderr(io.StringIO()) as errors:
                    launched = herdr.launch_prepared_agent("fixture", destination, prepared, "claude", [],
                        herdr.NoOpeningPrompt(), 10_000, agent="worker")
                self.assertEqual(launched.pane, pane)
                assert isinstance(launched.outcome, herdr.AgentNotStarted)
                self.assertIsInstance(launched.outcome, herdr.PromptNotSubmitted)
                commands = self.commands()
                if isinstance(destination, herdr.SplitPane):
                    self.assertIn(["--session", "fixture", "pane", "rename", pane, "worker"], commands)
                    self.assertEqual(commands.count(["--session", "fixture", "pane", "close", pane]), 1)
                    self.assertEqual(self.herdr.panes(), [])
                    self.assertIn(f"herdr fixture:{pane}: agent start failed: {launched.outcome.reason}; pane closed\n",
                                  errors.getvalue())
                else:
                    self.assertFalse(any(command[2:4] in (["pane", "close"], ["tab", "close"], ["server", "stop"])
                                         for command in commands))
                    self.assertEqual([row["pane_id"] for row in self.herdr.panes()], [pane])
                    self.assertNotIn("pane closed", errors.getvalue())
                self.assertFalse(any(command[2:4] == ["agent", "prompt"] for command in commands))

    def test_invalid_claude_override_closes_the_new_tab(self) -> None:
        self.share()
        pane = "w1:p2"
        self.configure_startup_shell(pane)
        sibling = {"pane_id": "w1:p1", "tab_id": "w1:t1"}
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
            sibling, {"pane_id": pane, "tab_id": "w1:t2"}]}}))
        closed_responses = {**self.responses, "--session fixture pane list": {
            "stdout": json.dumps({"result": {"panes": [sibling]}}), "code": 0}}
        self.responses["--session fixture tab close w1:t2"] = {
            "stdout": "", "code": 0,
            "write_files": {str(self.responses_path): json.dumps(closed_responses)}}
        write_text_atomic(self.responses_path, json.dumps(self.responses))
        override = str(self.root / "missing-claude")
        prepared = herdr.PreparedAgentEnvironment(self.root, {})

        with (patch.dict(os.environ, {"CLAUDE_BIN": override}),
              patch.object(herdr, "open_tab", return_value=pane),
              redirect_stderr(io.StringIO()) as errors):
            launched = herdr.launch_prepared_agent("fixture", herdr.NewTab("workers", "worker"),
                prepared, "claude", [], herdr.NoOpeningPrompt(), 5_000, agent="worker")

        self.assertEqual(launched.outcome, herdr.AgentNotStarted(f"CLAUDE_BIN is not executable: {override}"))
        self.assertIn(["--session", "fixture", "tab", "close", "w1:t2"], self.commands())
        self.assertEqual([row["pane_id"] for row in self.herdr.panes()], [sibling["pane_id"]])
        self.assertIn("pane closed", errors.getvalue())

    def test_pane_activity_distinguishes_shell_from_foreground_commands(self) -> None:
        for foreground, names, expected in (
            (3392858, ("zsh",), herdr.PaneAtShell()),
            (3393000, ("claude", "node"), herdr.PaneRunning(("claude", "node"))),
            (3393001, ("zsh",), herdr.PaneRunning(("zsh",))),
        ):
            with self.subTest(foreground=foreground):
                self.configure_herdr(["pane", "process-info", "--pane", "w1:p1"], json.dumps({
                    "id": "cli:pane:process_info", "result": {"type": "pane_process_info", "process_info": {
                        "pane_id": "w1:p1", "shell_pid": 3392858,
                        "foreground_process_group_id": foreground,
                        "foreground_processes": [{"name": name, "pid": foreground + index,
                            "argv": [name], "cmdline": name, "cwd": "/tmp"} for index, name in enumerate(names)],
                    }},
                }))
                self.assertEqual(self.herdr.pane_activity("w1:p1"), expected)

    def test_pane_activity_rejects_malformed_process_info(self) -> None:
        valid: dict[str, object] = {"shell_pid": 10, "foreground_process_group_id": 10,
                                   "foreground_processes": [{"name": "zsh"}]}
        malformed: list[object] = [
            None, [], {}, {**valid, "shell_pid": "10"}, {**valid, "shell_pid": True},
            {**valid, "foreground_process_group_id": 0},
            {**valid, "foreground_process_group_id": None},
            {**valid, "foreground_processes": {}},
            {**valid, "foreground_processes": ["zsh"]},
            {**valid, "foreground_processes": [{}]},
            {**valid, "foreground_processes": [{"name": 10}]},
        ]
        for info in malformed:
            with self.subTest(info=info):
                self.configure_herdr(["pane", "process-info", "--pane", "w1:p1"], json.dumps({
                    "result": {"process_info": info},
                }))
                with self.assertRaises(herdr_types.HerdrFailure):
                    _ = self.herdr.pane_activity("w1:p1")

    def test_prompt_refusal_raises_blocked_without_retry(self) -> None:
        self.configure_herdr(["agent", "prompt", "pane-1", script_prompt("work")], code=1, stderr=json.dumps({"error": {"code": "agent_blocked", "message": "permission dialog"}}))
        client = self.herdr
        with (self.prompt_target(client, "pane-1", "fixture-submission"),
              self.assertRaises(pane_reader.AgentBlocked)):
            client.prompt("pane-1", "work", target="fixture-submission")
        self.assertEqual(len(self.commands()), 1)

    def test_a_text_too_long_for_an_argument_goes_through_the_socket(self) -> None:
        client = self.herdr
        starts = herdr.SubmitStarts(1500)
        wait = {"until": ["working", "blocked"], "timeout_ms": 1500}
        with (patch.object(client, "run") as command,
              patch.object(client, "socket_request", return_value={}) as request):
            client._prompt("pane-1", "Short.")  # pyright: ignore[reportPrivateUsage]
            command.assert_called_once_with("agent", "prompt", "pane-1", "Short.")
            request.assert_not_called()
            for text, proof, expected in (("w" * 200_000, herdr.SUBMIT_UNPROVED, None), ("é" * 70_000, starts, wait)):
                client._prompt("pane-1", text, proof=proof)  # pyright: ignore[reportPrivateUsage]
                self.assertEqual(request.call_args, call("agent.prompt", target="pane-1", text=text, wait=expected))
            request.reset_mock()
            with self.assertRaisesRegex(pane_reader.HerdrCommandNotStarted, "longer than herdr accepts"):
                client._prompt("pane-1", "w" * 1_100_000)  # pyright: ignore[reportPrivateUsage]
            request.assert_not_called()
            command.assert_called_once()

    def test_untracked_idle_pane_with_an_empty_composer_is_ready_without_a_transcript_turn(self) -> None:
        self.configure_herdr(["agent", "get", "pane-1"], json.dumps({"result": {"agent": {"agent_status": "idle"}}}))
        self.configure_herdr(["pane", "read", "pane-1", "--source", "visible", "--format", "ansi"], "────────\n❯ \n────────")
        transcript = herdr.SessionTranscript(self.root / "home/.claude", "untracked-session")
        path = transcript.config_dir / "projects/project/untracked-session.jsonl"
        path.parent.mkdir(parents=True)
        _ = path.write_text("")
        with redirect_stderr(io.StringIO()) as output:
            state = self.herdr.prompt_input_state("pane-1")
        self.assertIsInstance(state, herdr.PromptInputReady)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(path.read_text(), "")

    def test_untracked_ready_pane_with_text_in_the_composer_is_not_ready(self) -> None:
        self.configure_herdr(["agent", "get", "pane-1"], json.dumps({"result": {"agent": {"agent_status": "idle"}}}))
        self.configure_herdr(["pane", "read", "pane-1", "--source", "visible", "--format", "ansi"], "────────\n❯ keep this draft\n────────")
        state = self.herdr.prompt_input_state("pane-1")
        self.assertIsInstance(state, herdr.PromptInputNotReady)
        self.assertEqual(cast(herdr.PromptInputNotReady, state).screen, "────────\n❯ keep this draft\n────────")

    def test_untracked_blocked_pane_is_not_ready(self) -> None:
        self.configure_herdr(["agent", "get", "pane-1"], json.dumps({"result": {"agent": {"agent_status": "blocked"}}}))
        self.configure_herdr(["pane", "read", "pane-1", "--source", "visible", "--format", "ansi"], "────────\n❯ \n────────")
        state = self.herdr.prompt_input_state("pane-1")
        self.assertIsInstance(state, herdr.PromptInputNotReady)
        self.assertEqual(cast(herdr.PromptInputNotReady, state).reason, "destination session is still loading")

    def test_explicit_false_readiness_keeps_an_idle_pane_not_ready(self) -> None:
        self.configure_herdr(["agent", "get", "pane-1"], json.dumps({"result": {"agent": {
            "agent_status": "idle", "interactive_ready": False}}}))
        self.configure_herdr(["pane", "read", "pane-1", "--source", "visible", "--format", "ansi"], "────────\n❯ \n────────")
        state = self.herdr.prompt_input_state("pane-1")
        self.assertIsInstance(state, herdr.PromptInputNotReady)
        self.assertEqual(cast(herdr.PromptInputNotReady, state).reason, "destination session is still loading")

    def test_non_boolean_readiness_stays_unknown(self) -> None:
        for value in (None, "true", 1):
            with self.subTest(value=value):
                self.configure_herdr(["agent", "get", "pane-1"], json.dumps({"result": {"agent": {
                    "agent_status": "idle", "interactive_ready": value}}}))
                with redirect_stderr(io.StringIO()) as output:
                    self.assertFalse(self.herdr.readiness("pane-1")["interactive_ready"])
                self.assertEqual(output.getvalue(), "herdr fixture:pane-1: readiness is unknown\n")

    def test_readiness_and_wait_states(self) -> None:
        self.configure_herdr(["agent", "get", "pane-1"], json.dumps({"result": {"agent": {"agent_status": "idle"}}}))
        self.assertEqual(self.herdr.readiness("pane-1"), {"agent_status": "idle", "interactive_ready": True})
        arguments = ["agent", "wait", "pane-1", "--until", "done", "--until", "idle", "--timeout", "20"]
        self.configure_herdr(arguments, json.dumps({"result": {"agent": {"agent_status": "done"}}}))
        self.assertEqual(self.herdr.wait_turn_end("pane-1", 20), herdr.ObservedAgentState(herdr.AgentStatus.DONE))
        self.configure_herdr(arguments, code=1, stderr=json.dumps({"error": {"code": "timeout", "message": "deadline"}}))
        self.assertEqual(self.herdr.wait_turn_end("pane-1", 20), herdr.WaitTimedOut())
        with patch.object(pane_reader, "run_program", side_effect=subprocess.TimeoutExpired("fake", 1)):
            self.assertEqual(self.herdr.wait_turn_end("pane-1", 20), herdr.WaitTimedOut())
        self.configure_herdr(arguments, json.dumps({"result": {"agent": {"agent_status": "blocked"}}}))
        with self.assertRaises(pane_reader.AgentBlocked):
            _ = self.herdr.wait_turn_end("pane-1", 20)

    def test_wait_turn_end_requests_done_and_idle(self) -> None:
        arguments = ["agent", "wait", "pane-1", "--until", "done", "--until", "idle", "--timeout", "20"]
        self.configure_herdr(arguments, json.dumps({"result": {"agent": {"agent_status": "idle"}}}))
        self.assertEqual(self.herdr.wait_turn_end("pane-1", 20), herdr.ObservedAgentState(herdr.AgentStatus.IDLE))
        self.assertEqual(self.commands(), [["--session", "fixture", *arguments]])

    def test_pane_reads_share_the_absolute_deadline_and_keep_the_default_timeout(self) -> None:
        reply = subprocess.CompletedProcess(["fixture"], 0, '{"result":{"agents":[]}}', "")
        with (patch.object(time, "monotonic", return_value=100.0),
              patch.object(pane_reader, "run_program", return_value=reply) as program):
            for deadline, expected in ((100.25, 0.25), (200.0, 10.0)):
                with self.subTest(deadline=deadline):
                    _ = self.herdr.read("pane-1", 40, joined=True, ansi=False, deadline=deadline)
                    self.assertEqual(cast(float, program.call_args.kwargs["timeout"]), expected)
                    self.assertEqual(self.herdr.agents(deadline=deadline), [])
                    self.assertEqual(cast(float, program.call_args.kwargs["timeout"]), expected)
            program.reset_mock()
            with self.assertRaisesRegex(pane_reader.HerdrLaunchRefused, "deadline passed"):
                _ = self.herdr.read("pane-1", 40, joined=True, ansi=False, deadline=99.0)
            program.assert_not_called()
            _ = self.herdr.read("pane-1", 40, joined=False, ansi=False)
            self.assertEqual(cast(float, program.call_args.kwargs["timeout"]), 10.0)
            self.assertEqual(self.herdr.agents(), [])
            self.assertEqual(cast(float, program.call_args.kwargs["timeout"]), 10.0)

    def test_run_program_refuses_launch_after_the_operation_deadline(self) -> None:
        with (operation_deadline.within(0.0), patch.object(subprocess, "run") as launch,
              self.assertRaisesRegex(pane_reader.HerdrLaunchRefused, "deadline passed")):
            _ = pane_reader.run_program(["fixture", "agent", "prompt"])
        launch.assert_not_called()

    def test_moved_pane_resolves_single_and_batched_process_places_from_retained_shell(self) -> None:
        server = self.process(10, 1, ["herdr", "server"], {})
        self.unix_socket(self.root / "config/herdr/sessions/fixture/herdr.sock", 100)
        self.socket_fd(server, 100)
        _ = self.process(11, 10, ["zsh"], {"HERDR_PANE_ID": "w1:p1"})
        _ = self.process(12, 11, ["claude"], {"HERDR_PANE_ID": "w1:p1", "STAFF_ID": "unit-id"})
        _ = self.process(13, 12, ["worker"], {"HERDR_PANE_ID": "w1:p1"})
        for pane in ("w2:p9", "w1:pA"):
            self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
                {"pane_id": pane, "workspace_id": pane.split(":")[0]}]}}))
            self.configure_herdr(["pane", "process-info", "--pane", pane],
                                 json.dumps({"result": {"process_info": {"shell_pid": 11}}}))
            expected = {pid: herdr.HerdrPlace("fixture", pane) for pid in (11, 12, 13)}
            with self.subTest(pane=pane):
                self.assertEqual(pane_reader.herdr_place_of(12), expected[12])
                self.log.unlink()
                self.assertEqual(pane_reader.herdr_places().placements, expected)
                self.assertEqual(self.commands().count(["--session", "fixture", "pane", "list"]), 1)
                self.assertEqual(self.commands().count(
                    ["--session", "fixture", "pane", "process-info", "--pane", pane]), 1)
                self.assertEqual({row.pid: row.place for row in herdr.herdr_processes()}, expected)
                self.assertEqual(next(row.marks for row in herdr.herdr_processes() if row.pid == 12), {})

        _ = self.process(14, 11, ["codex"], {"HERDR_PANE_ID": "w1:p1"})
        self.configure_herdr(["pane", "process-info", "--pane", pane],
                             json.dumps({"result": {"process_info": {"shell_pid": 11,
                                 "foreground_processes": [{"pid": 14, "argv": ["codex"]}]}}}))
        self.log.unlink()
        self.assertEqual({row.pid: row.place for row in herdr.herdr_processes()},
                         {**expected, 14: herdr.HerdrPlace("fixture", pane)})
        self.assertEqual(self.commands().count(["--session", "fixture", "pane", "list"]), 1)
        self.assertEqual(self.commands().count(
            ["--session", "fixture", "pane", "process-info", "--pane", pane]), 1)

    def test_missing_live_pane_never_returns_the_launch_environment_place(self) -> None:
        server = self.process(10, 1, ["herdr", "server"], {})
        self.unix_socket(self.root / "config/herdr/sessions/fixture/herdr.sock", 100)
        self.socket_fd(server, 100)
        _ = self.process(11, 10, ["claude"], {"HERDR_PANE_ID": "w1:p1"})
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": []}}))
        self.assertEqual(pane_reader.herdr_place_of(11), pane_reader.NotInHerdr())
        self.assertEqual(pane_reader.herdr_places().placements, {11: pane_reader.NotInHerdr()})
        self.assertEqual(herdr.herdr_processes(), [])

    def test_process_scan_keeps_launch_places_when_live_panes_are_unreadable(self) -> None:
        server = self.process(10, 1, ["herdr", "server"], {})
        self.unix_socket(self.root / "config/herdr/sessions/fixture/herdr.sock", 100)
        self.socket_fd(server, 100)
        expected: dict[int, herdr.HerdrPlace] = {}
        for pid in (11, 12, 13):
            pane = f"w1:p{pid}"
            _ = self.process(pid, 10, ["claude"], {"HERDR_PANE_ID": pane})
            expected[pid] = herdr.HerdrPlace("fixture", pane)
        for reply, code in (("", 0), ("not JSON", 0), ("", 1)):
            with self.subTest(reply=reply, code=code):
                self.configure_herdr(["pane", "list"], reply, code=code)
                self.log.unlink(missing_ok=True)
                self.assertEqual({row.pid: row.place for row in herdr.herdr_processes()}, expected)
                self.assertEqual(self.commands(), [["--session", "fixture", "pane", "list"]])
        with patch.dict(os.environ, {"HERDR_BIN": MISSING_HERDR_BIN}):
            self.assertEqual({row.pid: row.place for row in herdr.herdr_processes()}, expected)

    def test_process_scan_reads_live_panes_once_per_session(self) -> None:
        expected: dict[int, herdr.HerdrPlace] = {}
        for session, server_pid in (("fixture", 10), ("writing", 20)):
            server = self.process(server_pid, 1, ["herdr", "server"], {})
            self.unix_socket(self.root / f"config/herdr/sessions/{session}/herdr.sock", server_pid)
            self.socket_fd(server, server_pid)
            for pid in (server_pid + 1, server_pid + 2):
                pane = f"w1:p{pid}"
                _ = self.process(pid, server_pid, ["claude"], {"HERDR_PANE_ID": pane})
                expected[pid] = herdr.HerdrPlace(session, pane)
        unrelated = [self.process(pid, parent, ["unrelated"], {"HERDR_PANE_ID": "w1:p11"})
                     for pid, parent in ((30, 1), (31, 30))]
        contents_read: list[Path] = []
        paths_resolved: list[Path] = []
        read_bytes = Path.read_bytes
        resolve = Path.resolve

        def read_contents(path: Path) -> bytes:
            contents_read.append(path)
            return read_bytes(path)

        def resolve_path(path: Path, strict: bool = False) -> Path:
            paths_resolved.append(path)
            return resolve(path, strict=strict)

        self.log.unlink(missing_ok=True)
        with (patch.object(Path, "read_bytes", read_contents),
              patch.object(Path, "resolve", resolve_path)):
            self.assertEqual({row.pid: row.place for row in herdr.herdr_processes()}, expected)
        for process in unrelated:
            self.assertNotIn(process / "environ", contents_read)
            self.assertNotIn(process / "cwd", paths_resolved)
        self.assertCountEqual(self.commands(), [
            ["--session", "fixture", "pane", "list"],
            ["--session", "writing", "pane", "list"],
        ])

    def test_unreadable_live_panes_keep_the_launch_place(self) -> None:
        server = self.process(10, 1, ["herdr", "server"], {})
        self.unix_socket(self.root / "config/herdr/sessions/fixture/herdr.sock", 100)
        self.socket_fd(server, 100)
        _ = self.process(11, 10, ["claude"], {"HERDR_PANE_ID": "w1:p1"})
        place = herdr.HerdrPlace("fixture", "w1:p1")
        unknown = pane_reader.UnprovedHerdrPlacement("cannot read panes for herdr session fixture")
        readers: tuple[tuple[Callable[[], object], object], ...] = (
            (lambda: pane_reader.herdr_place_of(11), unknown),
            (lambda: pane_reader.herdr_places().placements, {11: unknown}),
            (lambda: [(row.pid, row.place) for row in herdr.herdr_processes()], [(11, place)]))
        for reply in ("not JSON", json.dumps({"result": {"panes": None}})):
            self.configure_herdr(["pane", "list"], reply)
            for read, expected in readers:
                with self.subTest(reply=reply, reader=read):
                    self.assertEqual(read(), expected)
        with patch.dict(os.environ, {"HERDR_BIN": MISSING_HERDR_BIN}):
            for read, expected in readers:
                with self.subTest(reader=read):
                    self.assertEqual(read(), expected)

    def test_darwin_unreadable_live_panes_keep_the_launch_place(self) -> None:
        self.darwin()
        uid = os.getuid()
        self.darwin_process_table(f"70 1 {uid} herdr server\n71 70 {uid} claude\n")
        self.darwin_sockets(f"p70\nf3\nn{self.root}/config/herdr/sessions/writing/herdr.sock\n")
        self.darwin_environment(71, "claude", "HERDR_PANE_ID=w1:p1")
        self.configure(["--session", "writing", "pane", "list"], "not JSON")
        place = herdr.HerdrPlace("writing", "w1:p1")
        unknown = pane_reader.UnprovedHerdrPlacement("cannot read panes for herdr session writing")
        readers: tuple[tuple[Callable[[], object], object], ...] = (
            (lambda: pane_reader.herdr_place_of(71), unknown),
            (lambda: pane_reader.herdr_places().placements, {71: unknown}),
            (lambda: [(row.pid, row.place) for row in herdr.herdr_processes()], [(71, place)]))
        for read, expected in readers:
            with self.subTest(reader=read):
                self.assertEqual(read(), expected)

    def test_darwin_moved_pane_resolves_processes_from_the_retained_shell(self) -> None:
        self.darwin()
        uid = os.getuid()
        self.darwin_process_table(f"70 1 {uid} herdr server\n71 1 {uid} zsh\n72 71 {uid} claude\n")
        self.darwin_sockets(f"p70\nf3\nn{self.root}/config/herdr/sessions/writing/herdr.sock\n")
        self.configure(["--session", "writing", "pane", "list"], json.dumps({"result": {"panes": [
            {"pane_id": "w2:p9", "workspace_id": "w2"}]}}))
        self.configure(["--session", "writing", "pane", "process-info", "--pane", "w2:p9"],
                       json.dumps({"result": {"process_info": {"shell_pid": 71}}}))
        for pid, command in ((71, "zsh"), (72, "claude")):
            self.darwin_environment(pid, command, "HERDR_PANE_ID=w1:p1")
        self.configure(["-a", "-p", "71,72", "-d", "cwd", "-Fpn"],
                       "".join(f"p{pid}\nfcwd\nn{self.root}\n" for pid in (71, 72)))
        expected = {pid: herdr.HerdrPlace("writing", "w2:p9") for pid in (71, 72)}
        self.assertEqual(pane_reader.herdr_places().placements, expected)
        self.assertEqual(self.commands().count(["--session", "writing", "pane", "list"]), 1)
        self.assertEqual({row.pid: row.place for row in herdr.herdr_processes()}, expected)
        self.assertEqual(pane_reader.herdr_place_of(72), expected[72])

    def test_linux_user_tmux_is_never_attributed_to_its_outer_herdr_pane(self) -> None:
        self.configure(["--session", "fixture", "pane", "list"],
                       json.dumps({"result": {"panes": [{"pane_id": "native"}]}}))
        server = self.process(10, 1, ["/fixture/herdr", "server"], {})
        self.unix_socket(self.root / "config/herdr/sessions/fixture/herdr.sock", 100)
        self.socket_fd(server, 100)
        _ = self.process(11, 10, ["/bin/tmux"], {"HERDR_PANE_ID": "outer"})
        _ = self.process(12, 11, ["/bin/claude"], {"HERDR_PANE_ID": "outer", "TMUX_PANE": "%1"})
        _ = self.process(13, 10, ["/bin/claude"], {"HERDR_PANE_ID": "native", "TMUX_PANE": ""})
        self.assertEqual(pane_reader.herdr_place_of(12), pane_reader.NotInHerdr())
        self.assertEqual(pane_reader.herdr_place_of(13), herdr.HerdrPlace("fixture", "native"))
        self.assertEqual([row.pid for row in herdr.herdr_processes() if row.command == "claude"], [13])

    def test_linux_deleted_cwd_preserves_the_process_marks_and_place(self) -> None:
        server = self.process(10, 1, ["/fixture/herdr", "server"], {})
        self.unix_socket(self.root / "config/herdr/sessions/fixture/herdr.sock", 100)
        self.socket_fd(server, 100)
        marks = {"CODEX_THREAD_ID": "unit"}
        process = self.process(12, 10, ["/bin/claude"], {**marks, "HERDR_PANE_ID": "pane-1"})
        (process / "cwd").unlink()
        (process / "cwd").symlink_to(self.root / "deleted-directory")
        rows = herdr.herdr_processes()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].pid, rows[0].command, rows[0].place, rows[0].marks),
                         (12, "claude", herdr.HerdrPlace("fixture", "pane-1"), marks))
        self.assertIsInstance(rows[0].working_directory, herdr.UnreadableCwd)

    def test_process_place_named_default_and_nonherdr(self) -> None:
        self.configure(["--session", "fixture", "pane", "list"],
                       json.dumps({"result": {"panes": [{"pane_id": "pane-1"}]}}))
        self.configure(["--session", "default", "pane", "list"],
                       json.dumps({"result": {"panes": [{"pane_id": "pane-default"}]}}))
        server = self.process(10, 1, ["/fixture/herdr", "--session", "fixture", "server"], {})
        self.unix_socket(self.root / "config/herdr/sessions/fixture/herdr.sock", 100)
        self.socket_fd(server, 100)
        _ = self.process(11, 10, ["/bin/shell"], {})
        _ = self.process(12, 11, ["/bin/sleep", "600"], {"HERDR_PANE_ID": "pane-1"})
        self.assertEqual(pane_reader.herdr_place_of(12), herdr.HerdrPlace("fixture", "pane-1"))
        server = self.process(20, 1, ["/fixture/herdr", "server"], {})
        self.unix_socket(self.root / "config/herdr/herdr.sock", 200)
        self.socket_fd(server, 200)
        _ = self.process(21, 20, ["/bin/sleep"], {"HERDR_PANE_ID": "pane-default"})
        self.assertEqual(pane_reader.herdr_place_of(21), herdr.HerdrPlace("default", "pane-default"))
        _ = self.process(30, 1, ["/bin/program", "server"], {"HERDR_PANE_ID": "pane-foreign"})
        self.assertIsInstance(pane_reader.herdr_place_of(30), pane_reader.UnprovedHerdrPlacement)
        self.assertEqual(pane_reader.herdr_place_of(11), pane_reader.NotInHerdr())
        self.assertIsInstance(pane_reader.herdr_place_of(99), pane_reader.UnprovedHerdrPlacement)

    def test_server_environment_finds_attach_and_handoff_servers_by_socket(self) -> None:
        commands = (["/fixture/herdr", "server"], ["/fixture/herdr", "--handoff", "replacement"])
        for offset, arguments in enumerate(commands):
            name = f"fixture{offset}"
            with self.subTest(arguments=arguments):
                environment = {"HERDR_SESSION": name, "CLAUDE_CONFIG_DIR": "/account",
                               "CLAUDE_CODE_REMOTE_MEMORY_DIR": "/memory", "VALUE": "one=two"}
                path = self.root / "config" / "herdr" / "sessions" / name / "herdr.sock"
                inode = 813310542 + offset * 2
                self.unix_socket(path, inode)
                self.unix_socket(path, inode + 1, listening=False)
                server = self.process(10 + offset, 1, arguments, environment)
                self.socket_fd(server, inode)
                self.socket_fd(server, inode, fd=4)
                # A connected client shares the path, but never the listener inode.
                client = self.process(20 + offset, 1, ["/fixture/herdr", "--session", name,
                    "session", "attach", name], {"CLAUDE_CONFIG_DIR": "/client-account"})
                self.socket_fd(client, inode + 1)
                # An argv match without the listening fd must not win discovery.
                _ = self.process(30 + offset, 1, ["/fixture/herdr", "--session", name, "server"],
                                 {"CLAUDE_CONFIG_DIR": "/old-server-account"})
                self.assertEqual(herdr.server_environment(name), environment)

    def test_server_environment_uses_root_socket_for_default_session(self) -> None:
        self.unix_socket(self.root / "config/herdr/herdr.sock", 100)
        server = self.process(10, 1, ["/fixture/herdr", "server"], {"ACCOUNT": "default-server"})
        self.socket_fd(server, 100)
        self.unix_socket(self.root / "config/herdr/sessions/default/herdr.sock", 200)
        decoy = self.process(20, 1, ["/fixture/herdr", "server"], {"ACCOUNT": "nested-decoy"})
        self.socket_fd(decoy, 200)
        self.assertEqual(herdr.server_environment("default"), {"ACCOUNT": "default-server"})

    def test_server_environment_uses_config_directory_with_spaces(self) -> None:
        path = self.root / "configuration with spaces/herdr/sessions/fixture/herdr.sock"
        self.unix_socket(path, 100)
        server = self.process(10, 1, ["/fixture/herdr", "server"], {"ACCOUNT": "configured"})
        self.socket_fd(server, 100)
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.root / "configuration with spaces")}):
            self.assertEqual(herdr.server_environment("fixture"), {"ACCOUNT": "configured"})

    def test_server_environment_defaults_to_home_config_directory(self) -> None:
        path = self.root / "home/.config/herdr/sessions/fixture/herdr.sock"
        self.unix_socket(path, 100)
        server = self.process(10, 1, ["/fixture/herdr", "server"], {"ACCOUNT": "home"})
        self.socket_fd(server, 100)
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": ""}):
            self.assertEqual(herdr.server_environment("fixture"), {"ACCOUNT": "home"})

    def test_process_snapshot_serves_roster_units_inventory_and_codex_from_one_scan(self) -> None:
        from scripts.message import roster
        from scripts.agents import inventory
        from scripts.production.staff_test_support import isolated_staff_file, unit_membership

        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        unit = unit_membership("production", "unit")
        codex = fixture_member("producer", name="codex-pane")

        server = self.process(10, 1, ["/fixture/herdr", "server"], {})
        self.unix_socket(self.root / "config/herdr/sessions/fixture/herdr.sock", 100)
        self.socket_fd(server, 100)
        _ = self.process(12, 10, ["/bin/claude"], {
            "HERDR_PANE_ID": "pane",
            "CLAUDE_CODE_SESSION_ID": unit.current_session,
        })
        _ = self.process(13, 10, ["/bin/codex"], {"HERDR_PANE_ID": "pane-codex", "CODEX_THREAD_ID": codex.current_session})
        from scripts.production import unit_lookup as lookup
        from scripts.message import sessions

        live = sessions.SessionRecord(pid=12, name="Unit", sessionId=unit.current_session,
                                      procStart="1", updatedAt=1, messagingSocketPath="", tmux="", formerNames=[])
        def pane_result(*arguments: str) -> dict[str, object]:
            if arguments == ("pane", "list"):
                return {"panes": [{"pane_id": pane} for pane in ("pane", "pane-codex")]}
            is_codex = arguments[-1] == "pane-codex"
            return {"process_info": {"foreground_processes": [
                {"pid": 13 if is_codex else 12, "argv": ["codex" if is_codex else "claude"]}]}}

        def native_process(pid: int, _kind: str, *_arguments: object) -> pane_reader.NativeAgentProcess:
            identity = unit.current_session if pid == 12 else codex.current_session
            return pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "1", {})

        with (patch.object(herdr, "live_sessions", return_value=[{"name": "fixture"}]),
              patch.object(herdr.Herdr, "agents", return_value=[{
                  "agent": "codex", "pane_id": "pane-codex", "agent_status": herdr.AgentStatus.IDLE,
                  "agent_session": herdr.ReportedAgentSession(str(codex.current_session)),
              }]),
              patch.object(lookup, "_claudes", return_value=(
                  {herdr.HerdrPlace("fixture", "pane"): {12: [live]}},
                  lookup.ClaudeRegistryEvidence({}, lookup.RecordsRead()))),
              patch.object(pane_reader.HerdrReader, "result", side_effect=pane_result),
              patch.object(pane_reader, "native_process", side_effect=native_process),
              patch.object(roster, "_codex_home_account", return_value=roster.AccountLabel("codex2")),
              patch.object(pane_reader, "process_sessions", wraps=PROCESS_SESSIONS) as scans):
            def read_callers() -> tuple[object, object, object]:
                return (roster._every_labeled_session(), inventory._unit_sessions(staff.snapshot()),  # pyright: ignore[reportPrivateUsage]
                        roster._herdr_codex_panes("fixture"))  # pyright: ignore[reportPrivateUsage]

            expected = read_callers()
            self.assertEqual(scans.call_count, 2)
            scans.reset_mock()
            with herdr.process_snapshot():
                observed = read_callers()
            self.assertEqual(scans.call_count, 1)
        self.assertEqual(observed, expected)
        self.assertIn(unit.id, cast(dict[str, object], observed[1]))
        self.assertEqual(cast(roster.Roster, observed[2]).entries[0].account, roster.AccountLabel("codex2"))

    def test_process_reads_outside_scope_and_after_scope_exit_are_fresh(self) -> None:
        with patch.object(pane_reader, "process_sessions", wraps=PROCESS_SESSIONS) as scans:
            self.assertEqual(herdr.herdr_processes(), [])
            self.assertEqual(herdr.herdr_processes(), [])
            self.assertEqual(scans.call_count, 2)
            with herdr.process_snapshot():
                self.assertEqual(herdr.herdr_processes(), [])
                with herdr.process_snapshot():
                    self.assertEqual(herdr.herdr_processes(), [])
            self.assertEqual(scans.call_count, 3)
            self.assertEqual(herdr.herdr_processes(), [])
            with herdr.process_snapshot():
                self.assertEqual(herdr.herdr_processes(), [])
            self.assertEqual(scans.call_count, 5)

    def test_process_snapshot_isolates_mutable_results_and_next_scope_sees_changes(self) -> None:
        server = self.process(10, 1, ["/fixture/herdr", "server"], {})
        self.unix_socket(self.root / "config/herdr/sessions/fixture/herdr.sock", 100)
        self.socket_fd(server, 100)
        process = self.process(12, 10, ["/bin/claude"], {"HERDR_PANE_ID": "pane", "CODEX_THREAD_ID": "first"})
        with herdr.process_snapshot():
            rows = herdr.herdr_processes()
            expected = herdr.herdr_processes()
            rows[0].marks["CODEX_THREAD_ID"] = "caller change"
            rows.clear()
            _ = process.joinpath("environ").write_bytes(b"HERDR_PANE_ID=pane\0CODEX_THREAD_ID=second\0")
            self.assertEqual(herdr.herdr_processes(), expected)
        with herdr.process_snapshot():
            self.assertEqual(herdr.herdr_processes()[0].marks["CODEX_THREAD_ID"], "second")

    def test_process_snapshot_does_not_change_scan_failure_or_retry(self) -> None:
        with (patch.object(pane_reader, "process_sessions", side_effect=[herdr_types.HerdrFailure("fixture scan failed"), {}]) as scans,
              herdr.process_snapshot()):
            with self.assertRaisesRegex(herdr_types.HerdrFailure, "fixture scan failed"):
                _ = herdr.herdr_processes()
            self.assertEqual(herdr.herdr_processes(), [])
            self.assertEqual(herdr.herdr_processes(), [])
            self.assertEqual(scans.call_count, 2)
        with patch.object(pane_reader, "proc_root", return_value=self.root / "missing") as roots:
            with herdr.process_snapshot():
                self.assertEqual(herdr.herdr_processes(), [])
                self.assertEqual(herdr.herdr_processes(), [])
            self.assertEqual(roots.call_count, 1)

    def test_action_reads_retire_report_snapshots_and_ignore_nested_report_scopes(self) -> None:
        with patch.object(pane_reader, "process_sessions", wraps=PROCESS_SESSIONS) as scans:
            with herdr.process_snapshot():
                _ = herdr.herdr_processes()
                _ = herdr.herdr_processes()
                self.assertEqual(scans.call_count, 1)
                with herdr.process_action():
                    with herdr.process_snapshot():
                        _ = herdr.herdr_processes()
                        _ = herdr.herdr_processes()
                self.assertEqual(scans.call_count, 3)
                _ = herdr.herdr_processes()
                self.assertEqual(scans.call_count, 4)

    def test_action_retires_nested_snapshot_in_a_copied_context(self) -> None:
        from contextvars import copy_context

        with patch.object(pane_reader, "process_sessions", wraps=PROCESS_SESSIONS) as scans:
            with herdr.process_snapshot():
                _ = herdr.herdr_processes()
                copied = copy_context()
                nested = herdr.process_snapshot()
                copied.run(nested.__enter__)
                try:
                    _ = copied.run(herdr.herdr_processes)
                    self.assertEqual(scans.call_count, 1)
                    with herdr.process_action():
                        _ = herdr.herdr_processes()
                    _ = copied.run(herdr.herdr_processes)
                    self.assertEqual(scans.call_count, 3)
                finally:
                    _ = copied.run(nested.__exit__, None, None, None)

    def test_copied_context_scans_fresh_after_snapshot_scope_closes(self) -> None:
        from contextvars import copy_context

        with patch.object(pane_reader, "process_sessions", wraps=PROCESS_SESSIONS) as scans:
            with herdr.process_snapshot():
                self.assertEqual(herdr.herdr_processes(), [])
                copied = copy_context()
                self.assertEqual(copied.run(herdr.herdr_processes), [])
                self.assertEqual(scans.call_count, 1)
            self.assertEqual(copied.run(herdr.herdr_processes), [])
            self.assertEqual(scans.call_count, 2)

    def test_process_action_refreshes_pane_evidence_inside_a_report(self) -> None:
        from scripts.production import unit_lookup

        self.configure(["--session", "default", "session", "list", "--json"],
                       json.dumps({"result": {"sessions": [{"name": "fixture", "running": True, "default": False,
                           "session_dir": "/fixture", "socket_path": "/fixture/socket"}]}}))
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": []}}))
        with herdr.observation_snapshot():
            self.assertEqual(unit_lookup.observed_session_labels(running=[]).unreadable_pane_lists, ())
            self.configure_herdr(["pane", "list"], "pane list denied", code=1)
            with herdr.process_action():
                reports = unit_lookup.observed_session_labels(running=[]).unreadable_pane_lists
            self.assertEqual([report.session for report in reports], ["fixture"])

    def test_report_reads_the_new_pane_reply_after_an_action(self) -> None:
        command = ["pane", "list"]
        self.configure_herdr(command, json.dumps({"result": {"panes": [{"pane_id": "before"}]}}))
        with herdr.observation_snapshot(), pane_reader.pane_snapshot() as panes:
            self.assertEqual([pane["pane_id"] for pane in panes("fixture")], ["before"])
            with herdr.process_action():
                self.configure_herdr(command, json.dumps({"result": {"panes": [{"pane_id": "after"}]}}))
            self.assertEqual([pane["pane_id"] for pane in panes("fixture")], ["after"])

    def test_darwin_shared_listener_is_a_placement_scan_failure(self) -> None:
        processes = [pane_reader.UserProcess(pid, 1, "herdr", pane_reader.ReadProcessArguments(("herdr",)))
                     for pid in (10, 20)]
        path = self.root / "config/herdr/herdr.sock"
        listeners = [pane_reader._BoundUnixSocket(pid, path) for pid in (10, 20)]  # pyright: ignore[reportPrivateUsage]
        for visible in (processes, processes[:1]):
            with (self.subTest(visible=len(visible)), patch.object(pane_reader, "_PLATFORM", "darwin"),
                  patch.object(pane_reader, "darwin_processes", return_value=visible),
                  patch.object(pane_reader, "darwin_bound_sockets", return_value=listeners)):
                observed = pane_reader.herdr_places()
                self.assertEqual(observed.placements, {})
                self.assertEqual(observed.scan_failures, ("cannot establish a socket owner for herdr session default",))

    def test_process_snapshot_is_released_on_error_and_not_shared_with_another_thread(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        with patch.object(pane_reader, "process_sessions", wraps=PROCESS_SESSIONS) as scans:
            with self.assertRaisesRegex(ValueError, "fixture scope failed"):
                with herdr.process_snapshot():
                    _ = herdr.herdr_processes()
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        self.assertEqual(pool.submit(herdr.herdr_processes).result(), [])
                    _ = herdr.herdr_processes()
                    self.assertEqual(scans.call_count, 2)
                    raise ValueError("fixture scope failed")
            _ = herdr.herdr_processes()
            self.assertEqual(scans.call_count, 3)

    def test_processes_skip_unreadable_and_limit_marks(self) -> None:
        server = self.process(10, 1, ["/fixture/herdr", "--session", "fixture", "server"], {})
        self.unix_socket(self.root / "config/herdr/sessions/fixture/herdr.sock", 100)
        self.socket_fd(server, 100)
        _ = self.process(12, 10, ["/bin/claude", "--model", "fixture"], {"HERDR_PANE_ID": "pane-1", "CODEX_THREAD_ID": "unit", "SECRET": "never returned"})
        unreadable = self.process(13, 10, ["/bin/sleep"], {"HERDR_PANE_ID": "pane-2"})
        unreadable.joinpath("environ").unlink()
        unreadable.joinpath("environ").mkdir()
        self.assertEqual(herdr.herdr_processes(), [herdr.HerdrProcess(12, herdr.HerdrPlace("fixture", "pane-1"), {"CODEX_THREAD_ID": "unit"}, "claude", str(self.root))])
        placements = pane_reader.herdr_places()
        self.assertIsInstance(placements.get(13), pane_reader.UnprovedHerdrPlacement)

    def test_ancestry_loop_is_skipped_and_vanished_cwd_keeps_placement(self) -> None:
        _ = self.process(10, 11, ["/bin/sh"], {"HERDR_PANE_ID": "pane-1"})
        _ = self.process(11, 10, ["/bin/sh"], {})
        self.assertIsInstance(pane_reader.herdr_place_of(10), pane_reader.UnprovedHerdrPlacement)
        server = self.process(20, 1, ["/fixture/herdr", "server"], {})
        self.unix_socket(self.root / "config/herdr/herdr.sock", 100)
        self.socket_fd(server, 100)
        process = self.process(21, 20, ["/bin/sleep"], {"HERDR_PANE_ID": "pane-2"})
        process.joinpath("cwd").unlink()
        rows = herdr.herdr_processes()
        self.assertEqual([(row.pid, row.place) for row in rows],
                         [(21, herdr.HerdrPlace("default", "pane-2"))])
        self.assertIsInstance(rows[0].working_directory, herdr.UnreadableCwd)

    def test_trust_ignores_inherited_git_repository_and_configuration(self) -> None:
        requested = self.root / "requested"
        foreign = self.root / "foreign"
        requested.mkdir()
        foreign.mkdir()
        clean_environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        clean_environment.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
        for directory in (requested, foreign):
            result = subprocess.run([GIT_BINARY, "init", str(directory)], env=clean_environment,
                                    capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 0, result.stderr)
        config = self.root / "claude.json"
        _ = config.write_text(json.dumps({"projects": {
            str(foreign): {"hasTrustDialogAccepted": True},
            str(requested): {"hasTrustDialogAccepted": False},
        }}))
        hostile_environment = {
            "PATH": str(Path(GIT_BINARY).parent), "GIT_DIR": str(foreign / ".git"),
            "GIT_WORK_TREE": str(foreign), "GIT_COMMON_DIR": str(foreign / ".git"),
            "GIT_CONFIG_GLOBAL": "/fixture/foreign-global", "GIT_CONFIG_SYSTEM": "/fixture/foreign-system",
            "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "*",
        }
        with patch.dict(os.environ, hostile_environment), patch.object(subprocess, "run", wraps=subprocess.run) as invoked:
            self.assertEqual(herdr.claude_trust(requested, config), herdr.Untrusted(requested, config, (requested,)))
            self.assertEqual(herdr.repository_trust_key(self.root), self.root)
            environment = cast(dict[str, str], invoked.call_args.kwargs["env"])
        self.assertEqual({key: value for key, value in environment.items() if key.startswith("GIT_")},
                         {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})

    def test_herdr_clients_and_their_children_keep_the_owning_session(self) -> None:
        self.configure(["--session", "owner", "pane", "list"],
                       json.dumps({"result": {"panes": [{"pane_id": "pane-owner"}]}}))
        server = self.process(10, 1, ["/fixture/herdr", "--session", "owner", "server"], {})
        self.unix_socket(self.root / "config/herdr/sessions/owner/herdr.sock", 100)
        self.socket_fd(server, 100)
        commands = [
            ["--session", "target", "agent", "prompt", "w2:p1", script_prompt("server")],
            ["--session", "target", "server", "stop"],
            ["--session=target", "server", "reload-config"],
            ["--session", "target", "status", "server"],
        ]
        for offset, arguments in enumerate(commands):
            pid = 20 + offset * 2
            _ = self.process(pid, 10, ["/fixture/herdr", *arguments], {"HERDR_PANE_ID": "pane-owner"})
            _ = self.process(pid + 1, pid, ["/bin/child"], {
                "HERDR_PANE_ID": "pane-owner", "CODEX_THREAD_ID": "unit",
            })
            with self.subTest(arguments=arguments):
                self.assertEqual(pane_reader.herdr_place_of(pid), herdr.HerdrPlace("owner", "pane-owner"))
                self.assertEqual(pane_reader.herdr_place_of(pid + 1), herdr.HerdrPlace("owner", "pane-owner"))
        processes = herdr.herdr_processes()
        self.assertEqual(len(processes), len(commands) * 2)
        self.assertTrue(all(process.place.session == "owner" for process in processes))
        self.assertEqual([process.marks for process in processes if process.command == "child"],
                         [{"CODEX_THREAD_ID": "unit"}] * len(commands))

    def test_socket_ownership_decides_place_despite_conflicting_argv(self) -> None:
        self.configure(["--session", "owner", "pane", "list"],
                       json.dumps({"result": {"panes": [{"pane_id": "pane-owner"}]}}))
        server = self.process(10, 1, ["/fixture/herdr", "--handoff", "--session=other", "server"], {})
        self.unix_socket(self.root / "config/herdr/sessions/owner/herdr.sock", 100)
        self.socket_fd(server, 100)
        _ = self.process(11, 10, ["/bin/sleep"], {"HERDR_PANE_ID": "pane-owner"})
        self.assertEqual(pane_reader.herdr_place_of(11), herdr.HerdrPlace("owner", "pane-owner"))

    def test_trust_uses_explicit_config_and_common_repository(self) -> None:
        config = self.root / "claude.json"
        _ = config.write_text(json.dumps({"projects": {"/repository": {"hasTrustDialogAccepted": True}}}))
        with patch.object(pane_reader, "run_program", return_value=subprocess.CompletedProcess(["git"], 0, "/repository/.git\n", "")):
            self.assertEqual(herdr.claude_trust(Path("/repository/worktree"), config),
                             herdr.Trusted(Path("/repository/worktree"), config, Path("/repository")))
        with patch.object(pane_reader, "run_program", return_value=subprocess.CompletedProcess(["git"], 1, "", "")):
            self.assertEqual(herdr.repository_trust_key(self.root), self.root)

    def trust_git(self, folder: Path, root: Path, main: Path) -> None:
        def result(argv: list[str], timeout: float = 10.0, *,
                   environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            _ = timeout, environment
            self.assertEqual(argv[2], str(folder))
            path = root if argv[-1] == "--show-toplevel" else main / ".git"
            return subprocess.CompletedProcess(argv, 0, str(path) + "\n", "")

        _ = cast(object, self.enterContext(patch.object(pane_reader, "run_program", side_effect=result)))

    def test_each_exact_folder_repository_root_and_main_key_trusts(self) -> None:
        folder = self.root / "worktree" / "nested"
        root = folder.parent
        main = self.root / "main"
        config = self.root / "claude.json"
        self.trust_git(folder, root, main)
        for key in (folder, root, main):
            with self.subTest(key=key):
                _ = config.write_text(json.dumps({"projects": {str(key): {"hasTrustDialogAccepted": True}}}))
                self.assertEqual(herdr.claude_trust(folder, config), herdr.Trusted(folder, config, key))

    def test_launch_trust_keeps_the_rest_of_the_target(self) -> None:
        folder = self.root / "worktree" / "nested"
        main = self.root / "main"
        self.trust_git(folder, folder.parent, main)
        target = self.root / "target.json"
        _ = target.write_text(json.dumps({"theme": "dark", "projects": {str(main): {"history": ["kept"]}}}))
        herdr.trust_claude_launch(folder, herdr.ClaudeTrustFile(target))
        self.assertEqual(json.loads(target.read_text()),
                         {"theme": "dark", "projects": {str(main): {"history": ["kept"], "hasTrustDialogAccepted": True}}})
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_a_refused_settings_lock_names_the_lock_and_the_next_step(self) -> None:
        folder = self.root / "worktree"
        self.trust_git(folder, folder, self.root / "main")
        target = self.root / "target.json"
        _ = target.write_text("{}")
        lock = self.root / "target.json.lock"
        _ = lock.write_text("not empty")
        with self.assertRaises(herdr_types.HerdrFailure) as refused:
            herdr.trust_claude_launch(folder, herdr.ClaudeTrustFile(target))
        self.assertIn(f"{lock}: the lock path of {target} is a file with content. "
                      + "Look at the content, remove the file, then start again.", str(refused.exception))
        self.assertEqual((target.read_text(), lock.read_text()), ("{}", "not empty"))

    def test_failed_first_trust_publication_leaves_no_target_and_a_rerun_recovers(self) -> None:
        folder = self.root / "worktree"
        main = self.root / "main"
        self.trust_git(folder, folder, main)
        target = self.root / "missing-target.json"
        with (patch("scripts.lib.atomic_file.os.replace", side_effect=OSError("disk full")),
              self.assertRaisesRegex(herdr_types.HerdrFailure, "trust anomaly")):
            herdr.trust_claude_launch(folder, herdr.ClaudeTrustFile(target))
        self.assertFalse(target.exists())
        herdr.trust_claude_launch(folder, herdr.ClaudeTrustFile(target))
        self.assertEqual(json.loads(target.read_text()), {"projects": {str(main): {"hasTrustDialogAccepted": True}}})
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_new_worktree_checks_main_checkout_not_trusted_showrunner_worktree(self) -> None:
        showrunner = self.root / "showrunner"
        main = self.root / "main"
        config = self.root / "claude.json"
        _ = config.write_text(json.dumps({"projects": {str(showrunner): {"hasTrustDialogAccepted": True}}}))

        def result(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            path = Path(argv[2]) if argv[-1] == "--show-toplevel" else main / ".git"
            return subprocess.CompletedProcess(argv, 0, str(path) + "\n", "")

        with patch.object(pane_reader, "run_program", side_effect=result):
            checked_folder = herdr.repository_trust_key(showrunner)
            self.assertEqual(checked_folder, main)
            self.assertEqual(herdr.claude_trust(checked_folder, config), herdr.Untrusted(main, config, (main,)))

    def test_agent_environment_removes_parent_identity_before_and_after_environment_loading(self) -> None:
        identities = {"STAFF_ID": "parent", "CLAUDE_CODE_SESSION_ID": "parent-Claude", "CODEX_THREAD_ID": "parent-Codex"}
        with patch.dict(os.environ, identities):
            environment = herdr.agent_base_environment({**identities, "KEPT_SETTING": "kept"}, frozenset())
        for key in identities:
            self.assertNotIn(key, environment)
        self.assertEqual(environment["KEPT_SETTING"], "kept")
        with patch.object(herdr.nix_env, "ensure", return_value=herdr.nix_env.NoEnvrc({**environment, **identities})):
            prepared = herdr.prepare_agent_environment(str(self.root), identities)
        assert isinstance(prepared, herdr.PreparedAgentEnvironment)
        for key in identities:
            self.assertNotIn(key, prepared.env)
        self.assertEqual(prepared.env["KEPT_SETTING"], "kept")


    def test_darwin_exited_child_fails_immediately_with_plain_message_and_existing_log(self) -> None:
        _, poll = self.detached_server()
        poll.return_value = 1
        self.configure_herdr(["status", "server"], "status: stopped\n")
        log = self.root / "config/herdr/sessions/fixture/herdr-server.log"
        log.parent.mkdir(parents=True)
        _ = log.write_text("server could not bind its socket\n")
        with patch.object(time, "sleep") as pause:
            with self.assertRaises(herdr_types.HerdrFailure) as raised:
                _ = herdr.start_server("fixture", 90_000)
            self.assertEqual(str(raised.exception), f"herdr server for fixture did not start; see {log}")
            pause.assert_not_called()
        self.assertEqual(self.commands(), [["--session", "fixture", "status", "server"]])


    def test_darwin_unreadable_startup_listener_fails_plainly_without_clearing(self) -> None:
        _ = self.detached_server()
        self.responses["--session fixture status server"] = [
            {"stdout": "status: stopped\n", "code": 0}, {"stdout": "status: running\n", "code": 0}]
        self.configure(["-n", "-P", "-a", "-U", "-u", str(os.getuid()), "-F", "pfn"],
                       code=1, stderr="inspection denied")
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "herdr server for fixture did not start"):
            _ = herdr.start_server("fixture", 90_000)
        self.assertFalse(any(command[2:3] == ["workspace"] for command in self.commands()))


    def test_darwin_spawn_failure_has_plain_start_message(self) -> None:
        spawn, _ = self.detached_server()
        spawn.side_effect = OSError("cannot execute")
        self.configure_herdr(["status", "server"], "status: stopped\n")
        with self.assertRaises(herdr_types.HerdrFailure) as raised:
            _ = herdr.start_server("fixture", 90_000)
        self.assertEqual(str(raised.exception), "herdr server for fixture did not start")


    def test_darwin_stop_runs_only_named_server_stop_and_reports_refusal(self) -> None:
        self.darwin()
        herdr.stop_session("foo.service")
        self.configure(["--session", "foo.service", "server", "stop"], code=1, stderr="stop refused")
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "stop refused"):
            herdr.stop_session("foo.service")
        self.assertEqual(self.commands(), [["--session", "foo.service", "server", "stop"]] * 2)


    def test_darwin_identity_distinguishes_no_terminal_and_refuses_missing_or_malformed_process(self) -> None:
        self.darwin()
        for terminal in ("??", "?", "-"):
            self.configure(["-o", "lstart=,tty=", "-p", "42"], f"Thu Oct 15 12:00:00 2026 {terminal}\n")
            self.assertEqual(pane_reader.darwin_process_identity(42).terminal, 0)
        for output in ("", "Thu Oct 15 12:00:00 2026", "malformed ttys001",
                       "Thu Oct 15 12:00:00 2026 ttys001\nThu Oct 15 12:00:00 2026 ??"):
            self.configure(["-o", "lstart=,tty=", "-p", "42"], output)
            with self.subTest(output=output), self.assertRaisesRegex(herdr_types.HerdrFailure, "process 42"):
                _ = pane_reader.darwin_process_identity(42)
        self.configure(["-o", "lstart=,tty=", "-p", "42"], code=1, stderr="process vanished")
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "process vanished"):
            _ = pane_reader.darwin_process_identity(42)

    def test_darwin_process_birth_names_an_exited_process_as_changing(self) -> None:
        self.darwin()
        self.configure(["-o", "lstart=,tty=", "-p", "42"], code=1)
        with self.assertRaises(pane_reader.NativeRegistryChanging) as raised:
            _ = pane_reader._process_birth(42)  # pyright: ignore[reportPrivateUsage]
        reason = str(raised.exception)
        self.assertEqual(reason, "pid 42: process exited")
        self.assertEqual(herdr.exited_process_pid(reason), 42)
        self.assertIsNone(herdr.exited_process_pid(f"read failed: {reason}"))
        self.assertIsNone(herdr.exited_process_pid(pane_reader.process_exit_reason(0)))
        self.configure(["-o", "lstart=,tty=", "-p", "42"], code=1, stderr="ps refused")
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "ps refused"):
            _ = pane_reader._process_birth(42)  # pyright: ignore[reportPrivateUsage]


    def test_darwin_environment_refuses_a_changed_command_or_failed_ps(self) -> None:
        self.darwin()
        self.darwin_environment(42, "claude", "HERDR_PANE_ID=w1:p1")
        self.responses["-o command= -p 42"] = [
            {"stdout": "claude\n", "code": 0}, {"stdout": "claude HERDR_PANE_ID=forged\n", "code": 0}]
        _ = self.responses_path.write_text(json.dumps(self.responses))
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "stable command"):
            _ = pane_reader.darwin_process_environment(42)
        self.configure(["-o", "command=", "-p", "42"], code=1, stderr="vanished")
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "vanished"):
            _ = pane_reader.darwin_process_environment(42)


    def test_darwin_unreadable_command_cannot_be_used_to_read_an_environment(self) -> None:
        self.darwin()
        self.darwin_environment(42, "(herdr)", "HERDR_SESSION=writing")
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "arguments are unreadable"):
            _ = pane_reader.darwin_process_environment(42)
        self.assertEqual(self.commands(), [["-o", "command=", "-p", "42"]])


    def test_darwin_server_environment_refuses_missing_ambiguous_or_unreadable_holders(self) -> None:
        self.darwin()
        path = self.root / "config/herdr/sessions/fixture/herdr.sock"
        for sockets in ("", f"p70\nf3\nn{path}\np71\nf3\nn{path}\n"):
            with self.subTest(sockets=sockets):
                self.darwin_sockets(sockets)
                with self.assertRaisesRegex(herdr_types.HerdrFailure, "session fixture.*listening socket holder"):
                    _ = herdr.server_environment("fixture")
        self.darwin_sockets(f"p70\nf3\nn{path}\n")
        self.configure(["-o", "command=", "-p", "70"], code=1, stderr="environment unavailable")
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "session fixture.*environment unavailable"):
            _ = herdr.server_environment("fixture")


    def test_darwin_unreadable_socket_listing_refuses_server_environment(self) -> None:
        self.darwin()
        self.configure(["-n", "-P", "-a", "-U", "-u", str(os.getuid()), "-F", "pfn"],
                       code=1, stderr="socket inspection denied")
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "session fixture.*socket inspection denied"):
            _ = herdr.server_environment("fixture")
        self.assertEqual(herdr.herdr_processes(), [])


    def test_panes_rejects_invalid_workspace_ids(self) -> None:
        client = self.herdr
        workspaces: tuple[object, ...] = (None, 3, True, [], {})
        for workspace in workspaces:
            with self.subTest(workspace=workspace), patch.object(client, "result", return_value={"panes": [
                    {"pane_id": "w1:p1", "label": "alpha", "workspace_id": workspace}]}):
                with self.assertRaisesRegex(herdr_types.HerdrFailure, "herdr pane workspace id: expected text"):
                    _ = client.panes()


    def test_tab_sessions_rejects_invalid_workspace_labels(self) -> None:
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": []}}))
        self.configure_herdr(["workspace", "list"], json.dumps({"result": {"workspaces": [
            {"workspace_id": "w1", "label": 3}]}}))
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "herdr workspace label: expected text"):
            _ = self.herdr.tab_sessions()


    def test_stop_checks_unit_after_server_refusal(self) -> None:
        self.configure_herdr(["server", "stop"], code=1, stderr="server failed")
        with self.assertRaises(herdr_types.HerdrFailure):
            herdr.stop_session("fixture")
        self.assertEqual(self.commands()[-1], ["--user", "stop", "herdr-fixture.service"])


    def test_focus_tab_of_shows_the_workspace_then_the_tab_and_refuses_a_missing_pane(self) -> None:
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
            {"pane_id": "w1:p1", "workspace_id": "w1", "tab_id": "w1:t1"},
            {"pane_id": "w2:p3", "workspace_id": "w2", "tab_id": "w2:t2"}]}}))
        self.herdr.focus_tab_of("w2:p3")
        self.assertEqual(self.commands(), [["--session", "fixture", "pane", "list"],
                                           ["--session", "fixture", "workspace", "focus", "w2"],
                                           ["--session", "fixture", "tab", "focus", "w2:t2"]])
        self.log.unlink()
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "herdr pane w9:p9 is not open in session fixture"):
            self.herdr.focus_tab_of("w9:p9")
        self.assertEqual(self.commands(), [["--session", "fixture", "pane", "list"]])


    def test_shared_session_is_never_stopped_and_close_agent_closes_only_the_tab(self) -> None:
        self.share()
        self.configure_startup_shell("w1:p2")
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "close one tab instead"):
            herdr.stop_session("fixture")
        self.responses["--session fixture pane list"] = [
            {"stdout": json.dumps({"result": {"panes": [
                {"pane_id": "w1:p1", "tab_id": "w1:t1"},
                {"pane_id": "w1:p2", "tab_id": "w1:t2"}]}}), "code": 0},
            {"stdout": json.dumps({"result": {"panes": [
                {"pane_id": "w1:p1", "tab_id": "w1:t1"}]}}), "code": 0},
        ]
        _ = self.responses_path.write_text(json.dumps(self.responses))
        herdr.close_agent("fixture", "w1:p2")
        self.assertEqual(self.commands(), [
            ["--session", "fixture", "pane", "list"],
            ["--session", "fixture", "pane", "process-info", "--pane", "w1:p2"],
            ["--session", "fixture", "tab", "close", "w1:t2"],
            ["--session", "fixture", "pane", "list"],
        ])
        self.assertNotIn(["--session", "fixture", "server", "stop"], self.commands())


    def test_close_agent_refuses_when_the_closed_pane_is_still_listed(self) -> None:
        self.share()
        self.configure_startup_shell("w1:p2")
        self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": [
            {"pane_id": "w1:p1", "tab_id": "w1:t1"}, {"pane_id": "w1:p2", "tab_id": "w1:t2"}]}}))
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "tab closure is not confirmed"):
            herdr.close_agent("fixture", "w1:p2")
        self.assertEqual(self.commands(), [
            ["--session", "fixture", "pane", "list"],
            ["--session", "fixture", "pane", "process-info", "--pane", "w1:p2"],
            ["--session", "fixture", "tab", "close", "w1:t2"],
            ["--session", "fixture", "pane", "list"],
        ])
        self.assertNotIn(["--session", "fixture", "server", "stop"], self.commands())


    def test_startup_cleanup_preserves_workspaces_with_activity_or_incomplete_evidence(self) -> None:
        _ = self.enterContext(patch.object(pane_reader, "run_program", side_effect=self.run_fake))
        workspace, pane = startup_shell("w1")
        scroll = pane_reader.json_object(pane["scroll"], "captured startup scroll")
        changed: list[tuple[str, dict[str, object], list[dict[str, object]]]] = [
            ("scrollback", {**workspace}, [{**pane, "scroll": {**scroll, "max_offset_from_bottom": 1}}]),
            ("typed input", {**workspace}, [{**pane, "revision": 1}]),
            ("second pane", {**workspace}, [{**pane}, {**pane, "pane_id": "w1:p2"}]),
            ("missing pane", {**workspace}, []),
            ("pane belongs elsewhere", {**workspace}, [{**pane, "pane_id": "w3:p1"}]),
            ("second tab", {**workspace, "tab_count": 2}, [{**pane}]),
            ("agent", {**workspace}, [{**pane, "agent": "claude"}]),
            ("agent status", {**workspace, "agent_status": "running"}, [{**pane}]),
            ("pane agent status", {**workspace}, [{**pane, "agent_status": "running"}]),
            ("cwd", {**workspace}, [{**pane, "cwd": str(self.root / "work")}]),
            ("foreground cwd", {**workspace}, [{**pane, "foreground_cwd": str(self.root / "work")}]),
            ("renamed", {**workspace, "label": "my shell"}, [{**pane}]),
            ("non-object scroll", {**workspace}, [{**pane, "scroll": []}]),
            ("null scroll", {**workspace}, [{**pane, "scroll": None}]),
            ("missing scroll offset", {**workspace}, [{**pane, "scroll": {
                key: value for key, value in scroll.items() if key != "max_offset_from_bottom"}}]),
            ("text scroll offset", {**workspace}, [{**pane, "scroll": {**scroll, "max_offset_from_bottom": "0"}}]),
            ("boolean revision", {**workspace}, [{**pane, "revision": False}]),
            ("boolean scrollback", {**workspace}, [{**pane, "scroll": {**scroll, "max_offset_from_bottom": False}}]),
            ("boolean tab count", {**workspace, "tab_count": True}, [{**pane}]),
            ("boolean pane count", {**workspace, "pane_count": True}, [{**pane}]),
        ]
        changed.extend((f"missing workspace {field}", {key: value for key, value in workspace.items() if key != field},
                        [{**pane}]) for field in ("label", "tab_count", "pane_count", "agent_status"))
        changed.extend((f"missing pane {field}", {**workspace},
                        [{key: value for key, value in pane.items() if key != field}])
                       for field in ("agent_status", "cwd", "foreground_cwd", "revision", "scroll"))
        for reason, candidate, members in changed:
            with self.subTest(reason=reason):
                self.log.unlink(missing_ok=True)
                self.configure_herdr(["workspace", "list"], json.dumps({"result": {"workspaces": [candidate]}}))
                self.configure_herdr(["pane", "list"], json.dumps({"result": {"panes": members}}))
                self.herdr.close_startup_workspaces("w2")
                self.assertEqual(self.commands(), [
                    ["--session", "fixture", "workspace", "list"],
                    ["--session", "fixture", "workspace", "list"],
                    ["--session", "fixture", "pane", "list"]])


    def test_generated_name_fits_suffix_and_launches_under_the_contract(self) -> None:
        for text, suffix in (("space é" * 20, "123"), (".", ""), ("..", ""), ("", "")):
            name = herdr.generated_session_name(text, suffix)
            self.configure(["--session", name, "status", "server"], "status: running")
            _ = herdr.start_server(name, 10_000)
            self.assertLessEqual(len(name.encode("ascii")), 64)
            if suffix:
                self.assertTrue(name.endswith("-123"))
            self.assertEqual(self.commands()[-1], ["--session", name, "status", "server"])


    def start_responses(self, timeout_ms: int, responses: list[CommandResponse]) -> list[str]:
        arguments = ["--session", "fixture", "agent", "start", "worker", "--kind", "codex",
                     "--pane", "pane-1", "--timeout", str(timeout_ms), "--", "--no-daemon", "resume", "conversation"]
        self.responses[" ".join(arguments)] = responses
        _ = self.responses_path.write_text(json.dumps(self.responses))
        return arguments


    def enforce_start_timeout_minimum(self) -> None:
        command = herdr.Herdr.start_command

        def constrained_command(client: herdr.Herdr, argv: list[str], kind: str, pane: str,
                                timeout: float) -> subprocess.CompletedProcess[str]:
            result = command(client, argv, kind, pane, timeout)
            if argv[3:5] == ["agent", "start"] and int(argv[argv.index("--timeout") + 1]) <= 3000:
                return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {
                    "code": "invalid_agent_timeout", "message": "timeout must exceed 3000 ms",
                }}))
            return result

        _ = cast(object, self.enterContext(patch.object(herdr.Herdr, "start_command", constrained_command)))


    def test_start_retries_busy_then_prompts_once(self) -> None:
        self.enforce_start_timeout_minimum()
        busy: CommandResponse = {"stdout": "", "code": 1, "stderr": json.dumps({"error": {
            "code": "agent_pane_busy", "message": "shell not yet available",
        }})}
        arguments = self.start_responses(10_000, [busy, busy, {"stdout": "", "code": 0}])
        pause = Mock()
        with patch.object(herdr, "time", SimpleNamespace(monotonic=lambda: 0, sleep=pause)):
            _ = self.herdr.start_agent("worker", "pane-1", "codex", ["resume", "conversation"],
                                       herdr.OpeningPrompt("continue\nworking"), 10_000,
                                       publication=herdr.LaunchPublicationTiming.AFTER_FORK_CHECKS)
        self.assertEqual(self.start_commands(), [arguments, arguments, arguments,
                                          ["--session", "fixture", "agent", "prompt", "pane-1", script_prompt("continue\nworking")]])
        self.assertEqual([call.args for call in pause.call_args_list], [(0.1,), (0.1,)])


    def test_read_sources_formats_keys_and_close(self) -> None:
        client = self.herdr
        foreground_test_support.write_argv(self.proc, 998042, ["bash"])
        foreground_test_support.write_argv(self.proc, 998043, ["claude"])
        with (patch.object(client, "panes", return_value=[{
                  "pane_id": "pane-1", "workspace_id": "w1", "session_id": None, "terminal_id": "terminal-1"}]),
              patch.object(client, "result", side_effect=[{"process_info": {
                  "shell_pid": 998042, "foreground_process_group_id": 998043,
                  "foreground_processes": [{"pid": 998043, "name": "claude", "argv": ["claude"]}]}}, {"process_info": {
                  "shell_pid": 998042, "foreground_process_group_id": 998042,
                  "foreground_processes": [{"pid": 998042, "name": "bash", "argv": ["bash"]}]}}]),
              patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport("keys-session"), "fixture-start", {})),
              patch.object(client, "composer", return_value=herdr.ComposerInput("")),
              patch.object(herdr, "_startup_processes", return_value=herdr.PaneAtShell())):
            _ = client.read("pane-1", 40, joined=False, ansi=False)
            _ = client.read("pane-1", 80, joined=True, ansi=True)
            _ = client.send_keys("pane-1", "ctrl-c", target="keys-session")
            _ = client.close_pane("pane-1", target="")
        self.assertEqual(self.commands(), [
            ["--session", "fixture", "pane", "read", "pane-1", "--source", "recent", "--lines", "40"],
            ["--session", "fixture", "pane", "read", "pane-1", "--source", "recent-unwrapped", "--lines", "80", "--format", "ansi"],
            ["--session", "fixture", "pane", "send-keys", "pane-1", "ctrl-c"],
            ["--session", "fixture", "pane", "close", "pane-1"],
        ])


    def test_server_environment_requires_a_listener_for_the_exact_session(self) -> None:
        self.unix_socket(self.root / "config/herdr/sessions/fixture/herdr.sock", 100, listening=False)
        self.unix_socket(self.root / "config/herdr/sessions/other/herdr.sock", 200)
        process = self.process(10, 1, ["/fixture/herdr", "--session", "fixture", "server"], {})
        self.socket_fd(process, 100)
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "session fixture.*listening socket, found 0"):
            _ = herdr.server_environment("fixture")


    def test_server_environment_never_uses_a_connected_client_as_holder(self) -> None:
        path = self.root / "config/herdr/sessions/fixture/herdr.sock"
        self.unix_socket(path, 100)
        self.unix_socket(path, 101, listening=False)
        client = self.process(10, 1, ["/fixture/herdr", "--session", "fixture", "session", "attach", "fixture"], {})
        self.socket_fd(client, 101)
        _ = self.process(20, 1, ["/fixture/herdr", "--session", "fixture", "server"], {})
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "session fixture.*socket holder, found 0"):
            _ = herdr.server_environment("fixture")


    def test_server_environment_refuses_two_listener_holders(self) -> None:
        self.unix_socket(self.root / "config/herdr/sessions/fixture/herdr.sock", 100)
        first = self.process(10, 1, ["/fixture/herdr", "server"], {"ACCOUNT": "first"})
        second = self.process(20, 1, ["/fixture/herdr", "--handoff"], {"ACCOUNT": "second"})
        self.socket_fd(first, 100)
        self.socket_fd(second, 100)
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "session fixture.*socket holder, found 2"):
            _ = herdr.server_environment("fixture")


    def test_server_environment_refuses_ambiguous_listeners(self) -> None:
        path = self.root / "config/herdr/sessions/fixture/herdr.sock"
        self.unix_socket(path, 100)
        self.unix_socket(path, 200)
        for pid, inode in ((10, 100), (20, 200)):
            process = self.process(pid, 1, ["/fixture/herdr", "server"], {})
            self.socket_fd(process, inode)
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "session fixture.*listening socket, found 2"):
            _ = herdr.server_environment("fixture")


    def test_server_environment_reports_unreadable_environment(self) -> None:
        self.unix_socket(self.root / "config/herdr/sessions/fixture/herdr.sock", 100)
        process = self.process(10, 1, ["/fixture/herdr", "server"], {})
        self.socket_fd(process, 100)
        process.joinpath("environ").unlink()
        process.joinpath("environ").mkdir()
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "session fixture.*cannot read process environment"):
            _ = herdr.server_environment("fixture")


    def test_server_environment_reports_unreadable_socket_table(self) -> None:
        self.proc.joinpath("net", "unix").mkdir(parents=True)
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "session fixture.*cannot read listening sockets"):
            _ = herdr.server_environment("fixture")


    def test_plain_calls_and_session_listing_translate_timeouts(self) -> None:
        with patch.object(pane_reader, "run_program", side_effect=subprocess.TimeoutExpired("fake", 10)):
            with self.assertRaisesRegex(herdr_types.HerdrFailure, "herdr pane list: no answer after 10 s"):
                _ = self.herdr.run("pane", "list")
            with self.assertRaisesRegex(herdr_types.HerdrFailure, "herdr pane list: no answer after 10 s"):
                _ = self.herdr.result("pane", "list")
            with self.assertRaisesRegex(herdr_types.HerdrFailure, "herdr session list: no answer after 10 s"):
                _ = herdr.live_sessions()


    def test_ancestor_trust_does_not_authorize_child_repository(self) -> None:
        folder = self.root / "worktree" / "nested"
        main = self.root / "main"
        config = self.root / "claude.json"
        _ = config.write_text(json.dumps({"projects": {str(self.root): {"hasTrustDialogAccepted": True}}}))
        self.trust_git(folder, folder.parent, main)
        self.assertEqual(herdr.claude_trust(folder, config),
                         herdr.Untrusted(folder, config, (folder, folder.parent, main)))


    def test_only_boolean_true_accepts_project_trust(self) -> None:
        config = self.root / "claude.json"
        with patch.object(pane_reader, "run_program", return_value=subprocess.CompletedProcess(["git"], 1, "", "")):
            refused_values: tuple[object, ...] = (False, 1, "true", None, {}, [])
            for value in refused_values:
                with self.subTest(value=value):
                    _ = config.write_text(json.dumps({"projects": {str(self.root): {"hasTrustDialogAccepted": value}}}))
                    self.assertEqual(herdr.claude_trust(self.root, config), herdr.Untrusted(self.root, config, (self.root,)))


    def test_missing_or_malformed_account_file_refuses_without_contents(self) -> None:
        config = self.root / "claude.json"
        self.assertEqual(herdr.claude_trust(self.root, config),
                         herdr.UnreadableTrustFile(self.root, config, "FileNotFoundError"))
        for contents, error_class in (("private malformed contents", "JSONDecodeError"),
                                      ("[]", "ValueError"), ('{"projects": []}', "ValueError")):
            with self.subTest(error_class=error_class, contents=contents):
                _ = config.write_text(contents)
                result = herdr.claude_trust(self.root, config)
                self.assertEqual(result, herdr.UnreadableTrustFile(self.root, config, error_class))
                self.assertEqual(str(result), f"cannot read {config} to check Claude trust ({error_class})")
                self.assertNotIn(contents, repr(result))
        with patch.object(Path, "read_text", side_effect=PermissionError("private exception detail")):
            result = herdr.claude_trust(self.root, config)
            self.assertEqual(str(result), f"cannot read {config} to check Claude trust (PermissionError)")
            self.assertNotIn("private exception detail", repr(result))
        _ = config.write_bytes(b"\xffprivate content")
        self.assertEqual(str(herdr.claude_trust(self.root, config)),
                         f"cannot read {config} to check Claude trust (UnicodeDecodeError)")


    def test_unreadable_account_file_identifies_the_claude_trust_check(self) -> None:
        config = self.root / "account file.json"
        self.assertEqual(str(herdr.UnreadableTrustFile(self.root, config, "PermissionError")),
                         f"cannot read {config} to check Claude trust (PermissionError)")


def layout_row_ids(names: list[str]) -> list[str]:
    rows = staff.initial_snapshot().rows
    return [next(row.id for row in rows if row.name == name) for name in names]


@contextmanager
def layout_codex_launch(home: Path) -> Generator[member_launch.ConfiguredLaunch]:
    """Supply a private Codex account for tests that exercise pane layout."""
    notes = home / "layout-launch-notes"
    write_codex_account(home / ".codex1", notes, "codex1")
    with patch.dict(os.environ, {"AGENT_NOTES_DIR": str(notes)}):
        yield member_launch.ConfiguredLaunch(
            NumberedAccountLabel("codex", 1), member_launch.ModelId("gpt-test"), member_launch.Effort("high"))


class LayoutHerdr(herdr.Herdr):
    """An in-memory herdr session: workspaces and tabs in order, one pane per tab."""

    def __init__(self, session: str = "fixture") -> None:
        with patch.dict(os.environ, {"HERDR_BIN": str(Path(herdr.__file__).with_name("fake_herdr.py"))}):
            super().__init__(session)
        self.spaces: list[tuple[str, str]] = []
        self.tabs: list[dict[str, str]] = []
        self.count: int = 0
        self.commands: list[tuple[str, ...]] = []
        self.focused_pane: str = ""
        self.focused_workspace: str = ""
        self.processes: set[tuple[Path, int]] = set()

    @override
    def socket_request(self, method: str, **params: object) -> dict[str, object]:
        self.commands.append((method, *(str(value) for value in params.values())))
        if method != "tab.move":
            raise AssertionError(f"unexpected socket request {method}: {params}")
        tab_id, index = str(params["tab_id"]), params["insert_index"]
        assert isinstance(index, int)
        workspace = next(pane["workspace_id"] for pane in self.tabs if pane["tab_id"] == tab_id)
        siblings = list(dict.fromkeys(pane["tab_id"] for pane in self.tabs if pane["workspace_id"] == workspace))
        siblings.insert(index, siblings.pop(siblings.index(tab_id)))
        ordered = iter(pane for tab in siblings for pane in self.tabs if pane["tab_id"] == tab)
        self.tabs = [next(ordered) if pane["workspace_id"] == workspace else pane for pane in self.tabs]
        return {}

    @override
    def _close_placeholders(self, workspace: str) -> bool:
        with patch.object(herdr, "Herdr", return_value=self):
            return super()._close_placeholders(workspace)

    @override
    def startup_processes(self, pane: str, kind: str, timeout: float) -> herdr.PaneStartupObservation:
        return herdr.PaneStartupObservation(herdr.PaneShell(42), herdr.PaneAtShell())

    def require_time(self, deadline: float) -> None:
        if time.monotonic() >= deadline:
            raise herdr_types.HerdrFailure("fixture command deadline exhausted")

    def new_id(self, kind: str) -> str:
        self.count += 1
        return f"{kind}{self.count}"

    def assign_session(self, tab: dict[str, str], name: str) -> None:
        rows = [row for row in staff.initial_snapshot().rows if row.name == name]
        workspace = next(label for identity, label in self.spaces if identity == tab["workspace_id"])
        parents = [row for row in staff.initial_snapshot().rows if row.kind == "showrunner" and row.name == workspace]
        parent = parents[0] if parents else fixture_member("showrunner", name=workspace)
        row = rows[0] if rows else parent if name == workspace else fixture_member("worker", name=name, parent=parent.id)
        if row.current_session == row.id:
            row = staff.update_current_session(row.current_session, staff.native_id(fixture_runtime_id("layout-runtime:" + name)))
        tab["session_id"] = row.current_session

    def add_tab(self, workspace: str, label: str) -> dict[str, object]:
        tab = {"tab_id": self.new_id("t"), "pane_id": self.new_id("p"), "workspace_id": workspace, "label": label}
        tab["terminal_id"] = "terminal-" + tab["pane_id"]
        if label != herdr.LAYOUT_PLACEHOLDER:
            self.assign_session(tab, label)
        self.tabs.append(tab)
        return {"tab": {"tab_id": tab["tab_id"]}, "root_pane": {"pane_id": tab["pane_id"]}}

    def layout(self) -> list[tuple[str, list[str]]]:
        return [(label, [tab["label"] for tab in self.tabs if tab["workspace_id"] == ident]) for ident, label in self.spaces]

    @override
    def result(self, *arguments: str, deadline: float = math.inf) -> dict[str, object]:
        self.require_time(deadline)
        match arguments[:2]:
            case ["agent", "list"]:
                return {"agents": []}
            case ["pane", "process-info"]:
                pane = next(tab for tab in self.tabs if tab["pane_id"] == arguments[-1])
                if "session_id" in pane and "HERDR_PROC" in os.environ:
                    pid = 992000 + self.tabs.index(pane)
                    # The facts of this pid never change, and each write rescans every fixture process.
                    proc = Path(os.environ["HERDR_PROC"])
                    if (proc, pid) not in self.processes or not (proc / str(pid) / "stat").exists():
                        fake_unit_host.process(os.environ, pid, 1, ["claude"], {})
                        self.processes.add((proc, pid))
                    registry = sessions.sessions_dir() / f"{pid}.json"
                    registry.parent.mkdir(parents=True, exist_ok=True)
                    _ = registry.write_text(json.dumps({"pid": pid, "procStart": "1", "name": pane["label"],
                        "sessionId": pane["session_id"], "updatedAt": 1, "messagingSocketPath": ""}))
                    return {"process_info": {"shell_pid": 42, "foreground_process_group_id": pid,
                        "foreground_processes": [{"pid": pid, "name": "claude", "argv": ["claude"]}]}}
                activity = self.pane_activity(arguments[-1])
                command = activity.commands[0] if isinstance(activity, herdr.PaneRunning) else "zsh"
                shell = int(pane.get("shell_pid", "42"))
                foreground = 43 if isinstance(activity, herdr.PaneRunning) else shell
                return {"process_info": {"shell_pid": shell, "foreground_process_group_id": foreground,
                    "foreground_processes": [{"pid": foreground, "name": command, "argv": [command]}]}}
            case ["workspace", "list"]:
                focused = next((pane for pane in self.tabs if pane["pane_id"] == self.focused_pane), dict[str, str]())
                return {"workspaces": [{"workspace_id": ident, "label": label,
                    "focused": ident == (self.focused_workspace or focused.get("workspace_id")), "active_tab_id": focused.get("tab_id", "")}
                    for ident, label in self.spaces]}
            case ["workspace", "create"]:
                ident = self.new_id("w")
                self.spaces.append((ident, arguments[arguments.index("--label") + 1]))
                result = self.add_tab(ident, herdr.LAYOUT_PLACEHOLDER)
                shell = 980000 + self.count
                self.tabs[-1]["shell_pid"] = str(shell)
                environment = dict(value.split("=", 1) for index, value in enumerate(arguments)
                                   if index and arguments[index - 1] == "--env")
                fake_unit_host.process(os.environ, shell, 1, ["zsh"], environment)
                return {**result, "workspace": {"workspace_id": ident}}
            case ["tab", "create"]:
                return self.add_tab(arguments[arguments.index("--workspace") + 1], arguments[arguments.index("--label") + 1])
            case ["tab", "list"]:
                shown = [tab for tab in self.tabs if "--workspace" not in arguments or tab["workspace_id"] == arguments[-1]]
                return {"tabs": [{**group[0], "pane_count": len(group)}
                    for tab_id in dict.fromkeys(p["tab_id"] for p in shown)
                    if (group := [p for p in shown if p["tab_id"] == tab_id])]}
            case ["pane", "list"]:
                return {"panes": [{**tab, "label": tab.get("pane_label", tab["label"]),
                    "focused": tab["pane_id"] == self.focused_pane,
                    "agent_session": {"value": tab.get("mark", tab.get("session_id", ""))}} for tab in self.tabs]}
            case ["pane", "move"]:
                self.commands.append(arguments)
                tab = next(tab for tab in self.tabs if tab["pane_id"] == arguments[2])
                self.tabs.remove(tab)
                moved = {**tab, "tab_id": self.new_id("t"), "workspace_id": arguments[arguments.index("--workspace") + 1]}
                if moved["workspace_id"] != tab["workspace_id"]:
                    moved["pane_id"] = self.new_id("p")
                self.tabs.append(moved)
                if "--no-focus" not in arguments:
                    self.focused_pane = moved["pane_id"]
                return {"move_result": {"changed": True, "created_tab": {"tab_id": moved["tab_id"]}, "pane": {"pane_id": moved["pane_id"]}}}
            case _:
                raise AssertionError(f"unexpected herdr call {arguments}")

    @override
    def pane_activity(self, pane: str) -> herdr.PaneAtShell | herdr.PaneRunning:
        return herdr.PaneAtShell()

    @override
    def run(self, *arguments: str, deadline: float = math.inf) -> str:
        self.require_time(deadline)
        self.commands.append(arguments)
        kind, action, ident, *values = arguments
        if action == "rename":
            for pane in self.tabs:
                if pane[kind + "_id"] == ident:
                    if kind == "tab" and "session_id" not in pane and values[0] != herdr.LAYOUT_PLACEHOLDER:
                        self.assign_session(pane, values[0])
                    pane["pane_label" if kind == "pane" else "label"] = values[0]
        elif action == "close":
            self.tabs = [pane for pane in self.tabs if pane[kind + "_id"] != ident]
            if kind == "workspace":
                self.spaces = [space for space in self.spaces if space[0] != ident]
        elif action == "focus":
            if kind == "pane":
                self.focused_pane = ident
            elif kind == "workspace":
                self.focused_workspace = ident
        else:
            raise AssertionError(f"unexpected herdr call {arguments}")
        return "{}"


TitledLayoutHerdr = LayoutHerdr


def split_tree(direction: str, ratio: float, first: object, second: object) -> dict[str, object]:
    def node(value: object) -> object:
        return {"type": "pane", "pane_id": value} if isinstance(value, str) else value
    return {"type": "split", "direction": direction, "ratio": ratio, "first": node(first), "second": node(second)}


class RowTabsHerdr(LayoutHerdr):
    """Model native sessions, split trees, and new public IDs at the transport boundary."""

    def __init__(self) -> None:
        super().__init__()
        self.unknown: set[str] = set()
        self.missing_argv: set[str] = set()
        self.zoomed: set[str] = set()
        self.focused_pane: str = "p1"
        self.trees: dict[str, dict[str, object]] = {"t0": split_tree("right", 0.3, "p0", "p1")}
        self.count: int = 100
        self.scans: list[herdr.RowPaneScan] = []

    @override
    def scan_row_panes(self, record: staff.StaffSnapshot,
                       panes: list[dict[str, object]], *,
                       launches: Mapping[str, pane_launch.PaneLaunch] | None = None) -> herdr.RowPaneScan:
        scan = super().scan_row_panes(record, panes, launches=launches)
        self.scans.append(scan)
        return scan

    @override
    def run(self, *arguments: str, deadline: float = math.inf) -> str:
        if arguments[:2] == ("pane", "focus"):
            raise herdr_types.HerdrFailure("usage: herdr pane focus --direction left|right|up|down [--pane ID|--current]")
        result = super().run(*arguments, deadline=deadline)
        if arguments[:2] == ("tab", "focus"):
            members = [pane for pane in self.tabs if pane["tab_id"] == arguments[2]]
            if not any(pane["pane_id"] == self.focused_pane for pane in members):
                self.focused_pane = members[0]["pane_id"]
        return result

    @override
    def socket_request(self, method: str, **params: object) -> dict[str, object]:
        if method == "layout.export":
            self.commands.append((method, *(str(value) for value in params.values())))
            tab = str(params["tab_id"])
            members = [pane for pane in self.tabs if pane["tab_id"] == tab]
            leaf: dict[str, object] = {"type": "pane", "pane_id": members[0]["pane_id"]}
            return {"layout": {"zoomed": tab in self.zoomed,
                "root": leaf if len(members) == 1 else self.trees[tab]}}
        return super().socket_request(method, **params)

    def native_process(self, pid: int, kind: str) -> pane_reader.NativeAgentProcess:
        if kind != "claude":
            raise ValueError("private native session is unavailable")
        return pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(self.tabs[pid - 991000]["session_id"]), "private-generation", {})

    def replace_leaf(self, tree: dict[str, object], pane: str, replacement: dict[str, object]) -> dict[str, object]:
        if tree.get("type") == "pane":
            return replacement if tree.get("pane_id") == pane else tree
        return {**tree, **{side: self.replace_leaf(pane_reader.json_object(tree[side], "fixture tree"), pane, replacement)
                          for side in ("first", "second")}}

    @override
    def result(self, *arguments: str, deadline: float = math.inf) -> dict[str, object]:
        if arguments[:2] == ("pane", "process-info"):
            pane = next(row for row in self.tabs if row["pane_id"] == arguments[-1])
            if pane["pane_id"] in self.unknown:
                raise herdr_types.HerdrFailure("private process facts are unavailable")
            if "session_id" not in pane:
                return {"process_info": {"shell_pid": 990042, "foreground_process_group_id": 990042,
                    "foreground_processes": [{"pid": 990042, "argv": ["zsh"], "name": "zsh"}]}}
            pid = 991000 + self.tabs.index(pane)
            process: dict[str, object] = {"pid": pid, "name": "claude"}
            if pane["pane_id"] not in self.missing_argv:
                process["argv"] = ["claude"]
                foreground_test_support.write_argv(pane_reader.proc_root(), pid, ["claude"], only_missing=True)
            return {"process_info": {"shell_pid": 990000 + self.tabs.index(pane),
                "foreground_process_group_id": pid, "foreground_processes": [process]}}
        if arguments[:2] == ("pane", "move") and "--tab" in arguments:
            self.commands.append(arguments)
            pane = next(pane for pane in self.tabs if pane["pane_id"] == arguments[2])
            tab = arguments[arguments.index("--tab") + 1]
            target = arguments[arguments.index("--target-pane") + 1]
            workspace = next(item["workspace_id"] for item in self.tabs if item["tab_id"] == tab)
            self.tabs.remove(pane)
            pane.update(tab_id=tab, workspace_id=workspace, pane_id=self.new_id("p"))
            self.tabs.append(pane)
            root = self.trees.get(tab, {"type": "pane", "pane_id": target})
            self.trees[tab] = self.replace_leaf(root, target, split_tree(
                arguments[arguments.index("--split") + 1], float(arguments[arguments.index("--ratio") + 1]), target, pane["pane_id"]))
            return {"move_result": {"changed": True, "pane": {"pane_id": pane["pane_id"]}}}
        return super().result(*arguments, deadline=deadline)


class RowTabTests(StaffTestCase):
    rows: dict[str, staff.StaffRow] = {}
    client: RowTabsHerdr = RowTabsHerdr()

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")})))
        self.rows = {}
        self.rows["parent"] = fixture_member("showrunner", name="new-production")
        self.rows["unit"] = fixture_member("unit", name="director", parent=self.rows["parent"].id)
        for key in ("split", "worker", "stopped"):
            self.rows[key] = fixture_member("worker", name=key, parent=self.rows["unit"].id)
        for key, row in self.rows.items():
            self.rows[key] = staff.update_current_session(row.current_session,
                staff.native_id(fixture_runtime_id("row-tab-runtime:" + key)))
        self.client = RowTabsHerdr()
        self.client.spaces = [("w1", "old-production"), ("w2", self.rows["parent"].name)]
        self.client.created_workspaces[self.rows["parent"].name] = "w2"
        for index, row in enumerate((self.rows["unit"], self.rows["split"], self.rows["worker"])):
            self.client.tabs.append({"pane_id": f"p{index}", "tab_id": "t0" if index < 2 else "t1",
                "workspace_id": "w1", "label": "duplicate-old-title", "pane_label": row.name, "session_id": row.current_session, "mark": "stale",
                "terminal_id": f"terminal-{index}"})
        proc = {"HERDR_PROC": str(self.root / "proc"), "HERDR_PLATFORM": "linux"}
        fake_unit_host.process(proc, 990042, 1, ["zsh"], {})
        _ = cast(object, self.enterContext(patch.dict(os.environ, proc)))
        _ = self.enterContext(patch.object(pane_reader, "native_process", side_effect=self.client.native_process))

    def bindings(self) -> list[tuple[str, str]]:
        return [(space["name"], tab["staff_id"]) for space in herdr.saved_layout("fixture")["workspaces"]
                for tab in space["tabs"]]

    @contextmanager
    def refused_command(self, method: Literal["run", "result"], prefix: tuple[str, ...], reason: str,
                        *, option: str = "") -> Generator[io.StringIO]:
        original = self.client.run if method == "run" else self.client.result
        def refuse(*arguments: str, deadline: float = math.inf) -> str | dict[str, object]:
            if arguments[:len(prefix)] == prefix and (not option or option in arguments):
                raise herdr_types.HerdrFailure(reason)
            return original(*arguments, deadline=deadline)
        with patch.object(self.client, method, side_effect=refuse), redirect_stderr(io.StringIO()) as errors:
            yield errors

    def assert_complete_rerun(self) -> None:
        self.client.commands.clear()
        self.assertFalse(self.client.move_row_tabs(self.rows["unit"].id))
        self.assertEqual(self.client.commands, [])

    def test_workspace_skips_a_closed_pane_but_the_claimed_pane_fails(self) -> None:
        reference = pane_launch.StaffLaunchReference(self.rows["unit"].id)
        missing = herdr_types.HerdrFailure("pane closed", "pane_not_found")
        with (patch.object(pane_launch, "read", return_value={"p0": {}}),
              patch.object(pane_launch, "launch_reference", return_value=reference),
              patch.object(pane_launch, "reference_panes", return_value=self.client.tabs[:2]),
              patch.object(self.client, "pane_activity", side_effect=[missing, herdr.PaneAtShell()]) as activity):
            _ = self.client.open_tab("new-production", "child", "/repo", {})
            self.assertEqual(activity.call_args_list, [call("p0"), call("p1")])
        failure = json.dumps({"error": {"code": "pane_not_found", "message": "pane not found"}})
        with (patch.object(pane_reader, "run_program", return_value=subprocess.CompletedProcess([], 1, failure, "")),
              self.assertRaisesRegex(herdr_types.HerdrFailure, "herdr pane process-info --pane own: pane_not_found")):
            _ = herdr.Herdr("fixture").pane_activity("own")

    def test_a_staff_root_has_no_parent_workspace(self) -> None:
        before = self.staff_file.read_bytes()
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "has no parent workspace"):
            _ = self.client.move_row_tabs(self.rows["parent"].id)
        self.assertEqual(self.client.commands, [])
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_layout_scan_retains_each_unknown_location_and_uses_the_supplied_snapshot(self) -> None:
        self.client.unknown.update(("p1", "p2"))
        self.client.tabs.append({**self.client.tabs[0], "pane_id": "foreign",
            "terminal_id": "foreign-terminal", "tab_id": "foreign-tab",
            "session_id": self.rows["parent"].current_session})
        record = staff.StaffSnapshot(tuple(row for row in staff.snapshot().rows
                                          if row.id != self.rows["parent"].id))

        with redirect_stderr(io.StringIO()) as errors:
            self.client.record_layout(record=record)

        self.assertEqual(len(self.client.scans), 1)
        scan = self.client.scans[0]
        self.assertEqual({row_id: [pane["pane_id"] for pane in panes]
                          for row_id, panes in scan.found.items()}, {self.rows["unit"].id: ["p0"]})
        self.assertEqual([(item.pane, item.tab, item.reason) for item in scan.unknown], [
            ("p1", "t0", "private process facts are unavailable"),
            ("p2", "t1", "private process facts are unavailable")])
        notes = errors.getvalue().splitlines()
        self.assertEqual(len(notes), 2)
        for pane, tab in (("p1", "t0"), ("p2", "t1")):
            self.assertEqual(sum(pane in line and tab in line for line in notes), 1)
        self.assertEqual(self.bindings(), [("old-production", self.rows["unit"].id)])
        for resolved in (False, True):
            with self.subTest(resolved=resolved), herdr.pane_evidence_run(), redirect_stderr(io.StringIO()) as errors:
                self.client.unknown.add("p1")
                self.client.record_layout(record=record)
                if resolved:
                    self.client.unknown.remove("p1")
                    self.assertIsInstance(herdr.Herdr.pane_activity(self.client, "p1"), herdr.PaneRunning)
                else:
                    with self.assertRaisesRegex(herdr_types.HerdrFailure, "private process facts are unavailable"):
                        _ = herdr.Herdr.pane_activity(self.client, "p1")
                self.client.record_layout(record=record)
                latest = self.client.scans[-1]
                self.assertEqual(any(pane["pane_id"] == "p1" for pane in latest.found.get(self.rows["split"].id, [])), resolved)
                self.assertEqual(any(item.pane == "p1" for item in latest.unknown), not resolved)
                self.assertEqual(sum("p1 tab t0" in line for line in errors.getvalue().splitlines()), 1)

    def test_layout_scan_refreshes_the_pane_list_after_pane_not_found(self) -> None:
        for closure in ("first scan", "still listed", "second scan"):
            with self.subTest(closure=closure):
                disappeared = closure == "first scan"
                pane = self.client.tabs[0]
                now = time.time()
                old = now - herdr.LAYOUT_KEEP_SECONDS - 1
                saved = herdr.SavedSpace(name="remembered", seen=old, tabs=[
                    herdr.SavedMemberTab(staff_id=self.rows["unit"].id, seen=old)])
                path = herdr.layout_path("fixture")
                path.parent.mkdir(parents=True, exist_ok=True)
                _ = path.write_text(json.dumps(herdr.SavedLayout(at=old, workspaces=[saved])))
                process_queries: list[str] = []
                pane_lists: list[list[str]] = []
                original = self.client.result

                def result(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
                    if arguments[:2] == ("pane", "list"):
                        pane_lists.append([tab["pane_id"] for tab in self.client.tabs])
                    if arguments[:2] == ("pane", "process-info"):
                        process_queries.append(arguments[-1])
                        if arguments[-1] == pane["pane_id"]:
                            if disappeared:
                                self.client.tabs.remove(pane)
                            raise herdr_types.HerdrFailure("pane_not_found: fixture pane is absent", "pane_not_found")
                    return original(*arguments, deadline=deadline)

                with (patch.object(self.client, "result", side_effect=result), redirect_stderr(io.StringIO()) as errors,
                      herdr.pane_evidence_run()):
                    self.client.record_layout()
                    if disappeared:
                        self.client.tabs.insert(0, pane)

                    self.assertEqual(process_queries, ["p0", "p1", "p2"])
                    self.assertEqual(pane_lists, [["p0", "p1", "p2"], ["p1", "p2"] if disappeared else ["p0", "p1", "p2"]])
                    self.assertEqual(herdr.saved_layout("fixture")["workspaces"][0], saved)
                    self.assertEqual(set(self.client.scans[-1].found), {self.rows["split"].id, self.rows["worker"].id})
                    if disappeared:
                        self.assertEqual(errors.getvalue(), "")
                    else:
                        self.assertIn("p0 tab t0: pane evidence is unknown: pane_not_found", errors.getvalue())
                    if closure == "second scan":
                        self.client.tabs.remove(pane)
                        try:
                            after_close = self.client.scan_row_panes(staff.initial_snapshot(), [dict(pane)])
                        finally:
                            self.client.tabs.insert(0, pane)
                        self.assertEqual(after_close.unknown, [
                            herdr.UnknownPane("p0", "t0", "pane closed during scan", changing=True)])

    def test_layout_scan_refreshes_once_after_several_panes_close(self) -> None:
        queries: list[tuple[str, ...]] = []
        original = self.client.result

        def result(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
            if arguments[0] == "pane":
                queries.append(arguments)
            if arguments[:3] == ("pane", "process-info", "--pane") and arguments[-1] in {"p0", "p1"}:
                self.client.tabs = [pane for pane in self.client.tabs if pane["pane_id"] != arguments[-1]]
                raise herdr_types.HerdrFailure("pane_not_found: fixture pane is absent", "pane_not_found")
            return original(*arguments, deadline=deadline)

        with patch.object(self.client, "result", side_effect=result), redirect_stderr(io.StringIO()) as errors:
            self.client.record_layout()

        self.assertEqual(queries, [("pane", "list"), ("pane", "process-info", "--pane", "p0"),
                                   ("pane", "process-info", "--pane", "p1"), ("pane", "process-info", "--pane", "p2"),
                                   ("pane", "list")])
        self.assertEqual(set(self.client.scans[-1].found), {self.rows["worker"].id})
        self.assertEqual(errors.getvalue(), "")

    def test_retitle_with_matching_titles_skips_process_queries(self) -> None:
        title = self.rows["unit"].name
        self.client.tabs[0]["label"] = title
        self.client.record_layout()
        self.assertIn(self.rows["unit"].id, [identity for _, identity in self.bindings()])

        with patch.object(self.client, "result", wraps=self.client.result) as queries:
            self.assertFalse(self.client.retitle("p0", title))

        self.assertFalse(any(query.args[:2] == ("pane", "process-info") for query in queries.call_args_list))

    def test_retitle_with_matching_titles_resolves_a_pending_reorder(self) -> None:
        owner = self.rows["unit"]
        other = self.rows["worker"]
        self.client.tabs[0]["label"] = owner.name
        self.client.record_layout()
        self.client.mark_tab_rename(owner.id)
        self.client.mark_tab_rename(other.id)

        self.assertTrue(self.client.retitle("p0", owner.name))

        saved = herdr.saved_layout("fixture")
        pending = {entry["staff_id"] for space in saved["workspaces"] for entry in space["tabs"]
                   if entry.get("sort_after_rename")}
        self.assertEqual(pending, {other.id})

    def test_retitle_uses_proved_rows_and_reports_an_unknown_pane_once(self) -> None:
        self.client.unknown.add("p2")
        self.client.tabs[1]["pane_label"] = "old-worker-label"

        with redirect_stderr(io.StringIO()) as errors:
            self.assertTrue(self.client.retitle_row(self.rows["split"].id))

        self.assertEqual(self.client.tabs[1]["pane_label"], "director-split")
        self.assertEqual(self.client.tabs[2]["pane_label"], self.rows["worker"].name)
        self.assertEqual(len(self.client.scans), 1)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        for text in ("p2", "t1", "private process facts are unavailable"):
            self.assertIn(text, errors.getvalue())

    def test_layout_scan_retries_missing_claude_arguments_before_warning(self) -> None:
        configuration = self.root / "configuration"
        _ = write_config_fixture(configuration / "shutdown.conf", "start_seconds=20\n")
        proc = self.root / "proc"
        uptime = proc / "uptime"
        ticks = os.sysconf("SC_CLK_TCK")
        process = proc / "991000"
        process.mkdir()
        # The relaunch supervisor leads the foreground group.
        _ = (process / "stat").write_text("991000 (claude) S 990500 990500 990000 0 990500 "
                                          + "0 " * 13 + str(100 * ticks))
        pane: dict[str, object] = dict(self.client.tabs[0])
        record = staff.snapshot()
        result = self.client.result

        def supervised(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
            payload = result(*arguments, deadline=deadline)
            if arguments[:2] == ("pane", "process-info"):
                pane_reader.json_object(payload["process_info"], "test process info")["foreground_process_group_id"] = 990500
            return payload

        for arguments_arrive in (True, False):
            with (self.subTest(arguments_arrive=arguments_arrive),
                  patch.dict(os.environ, config_environment(configuration)),
                  patch.object(self.client, "result", side_effect=supervised) as reads,
                  herdr.pane_evidence_run(), redirect_stderr(io.StringIO()) as errors):
                self.client.missing_argv = {"p0"}
                (process / "cmdline").unlink(missing_ok=True)
                _ = uptime.write_text("101.0 0.0\n")
                starting = self.client.scan_row_panes(record, [pane])
                self.assertEqual(starting.found, {})
                self.assertEqual(errors.getvalue(), "")
                self.assertEqual(reads.call_count, 2)
                self.assertEqual(starting.unknown, [herdr.UnknownPane("p0", "t0", "starting", starting=True)])

                if arguments_arrive:
                    def current(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
                        reply = supervised(*arguments, deadline=deadline)
                        if reads.call_count == 4:
                            foreground_test_support.write_argv(proc, 991000, ["claude"])
                        return reply

                    reads.side_effect = current
                _ = uptime.write_text("120.0 0.0\n")
                observed = self.client.scan_row_panes(record, [pane])
                self.assertEqual(self.client.scan_row_panes(record, [pane]), observed)
                self.assertEqual(reads.call_count, 4)
                if arguments_arrive:
                    self.assertEqual(observed.found, {self.rows["unit"].id: [pane]})
                    self.assertEqual(observed.unknown, [])
                    self.assertEqual(errors.getvalue(), "")
                else:
                    self.assertEqual(observed.found, {})
                    reason = "agent argv is unavailable: /proc read ENOENT"
                    self.assertEqual(observed.unknown, [
                        herdr.UnknownPane("p0", "t0", reason)])
                    self.assertEqual(errors.getvalue(),
                        f"herdr fixture:p0 tab t0: pane evidence is unknown: {reason}; row placement retained\n")

    def test_worker_launch_and_restart_use_their_own_start_limits(self) -> None:
        configuration = self.root / "configuration"
        _ = write_config_fixture(configuration / "shutdown.conf", "start_seconds=20\n")
        _ = write_config_fixture(configuration / "direct.conf", "pane_agent_start_seconds=90\n")
        proc = self.root / "proc"
        ticks = os.sysconf("SC_CLK_TCK")
        pane: dict[str, object] = dict(self.client.tabs[2])
        self.client.missing_argv = {"p2"}
        for worker, age, starting in ((True, 30, True), (False, 30, False), (True, 90, False)):
            with (self.subTest(worker=worker, age=age),
                  patch.dict(os.environ, config_environment(configuration)),
                  redirect_stderr(io.StringIO()) as errors):
                environment = {"HERDR_AGENT_PANE": "1"}
                if worker:
                    environment["UNIT_TEAM_ROLE"] = "impl"
                fake_unit_host.process(os.environ, 991002, 990002, [], environment, started=str(100 * ticks))
                _ = (proc / "uptime").write_text(f"{100 + age}.0 0.0\n")
                scan = self.client.scan_row_panes(staff.snapshot(), [pane])
                self.assertEqual(scan.found, {})
                self.assertEqual(len(scan.unknown), 1)
                self.assertEqual(scan.unknown[0].starting, starting)
                if starting:
                    self.assertEqual(errors.getvalue(), "")
                else:
                    self.assertIn("agent argv is unavailable", errors.getvalue())

    def test_node_pane_rereads_the_foreground_before_deciding_if_it_is_an_agent(self) -> None:
        pane: dict[str, object] = dict(self.client.tabs[2])
        pid = 991002
        ticks = os.sysconf("SC_CLK_TCK")
        fake_unit_host.process(os.environ, pid, 990002, [], {}, started=str(100 * ticks))
        _ = (self.root / "proc" / "uptime").write_text("101.0 0.0\n")
        current = self.rows["worker"].current_session
        native = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(current), "fixture-start", {})
        for program, script in (("node", "/opt/@openai/codex/bin/codex.js"), ("nodejs", "")):
            with self.subTest(program=program):
                (self.root / "proc" / str(pid) / "cmdline").unlink(missing_ok=True)
                def reply(*_arguments: str) -> dict[str, object]:
                    if script and reads.call_count == 2:
                        foreground_test_support.write_argv(self.root / "proc", pid, [program, script])
                    return {"process_info": {"shell_pid": 990002, "foreground_process_group_id": pid,
                                             "foreground_processes": [{"pid": pid, "name": program}]}}

                with (patch.object(self.client, "result", side_effect=reply) as reads,
                      patch.object(pane_reader, "native_process", return_value=native) as read_native,
                      redirect_stderr(io.StringIO()) as errors):
                    scan = self.client.scan_row_panes(staff.snapshot(), [pane])
                self.assertEqual(reads.call_args_list, [call("pane", "process-info", "--pane", "p2")] * 2)
                if script:
                    self.assertEqual(scan, herdr.RowPaneScan({self.rows["worker"].id: [pane]}, []))
                    self.assertEqual(errors.getvalue(), "")
                    read_native.assert_called_once_with(pid, "codex", current)
                else:
                    self.assertEqual(scan.found, {})
                    self.assertEqual(len(scan.unknown), 1)
                    self.assertFalse(scan.unknown[0].starting)
                    self.assertIn("agent argv is unavailable", errors.getvalue())
                    read_native.assert_not_called()

    def test_codex_row_retries_the_pid_without_arguments_and_checks_its_generation(self) -> None:
        self.assert_codex_row_retry("codex", "another foreground Codex process has no arguments")

    def test_codex_row_retries_the_node_descendant_without_arguments(self) -> None:
        self.assert_codex_row_retry("node", "a foreground Node process has no arguments")

    def assert_codex_row_retry(self, name: str, reason: str) -> None:
        pane: dict[str, object] = dict(self.client.tabs[2])
        current = self.rows["worker"].current_session
        native = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(current), "fixture-start", {})
        leader, child, shell = 991002, 991003, 990002
        first = {"pid": child, "name": name}
        second = {"pid": child, "name": "tool", "argv": ["tool"]}
        owner = {"pid": leader, "name": "codex", "argv": ["codex"]}
        proc = self.root / "proc"
        fake_unit_host.process(os.environ, child, leader, [], {})
        foreground_test_support.write_argv(proc, leader, ["codex"])
        state = proc / str(child) / "stat"
        _ = (proc / "uptime").write_text("101.0 0.0\n")

        def reply(process: Mapping[str, object]) -> dict[str, object]:
            return {"process_info": {"shell_pid": shell, "foreground_process_group_id": leader,
                                    "foreground_processes": [owner, process]}}

        ticks = os.sysconf("SC_CLK_TCK")
        before = f"{child} ({name}) S {leader} {leader} {shell} 0 {leader} " + "0 " * 13
        for fresh, start in ((second, 100), (second, 101), (first, 100)):
            with self.subTest(fresh=fresh, start=start):
                _ = state.write_text(before + str(100 * ticks))
                foreground_test_support.write_argv(proc, child, [])
                def reads(*_arguments: str) -> dict[str, object]:
                    if queries.call_count == 1:
                        return reply(first)
                    _ = state.write_text(before + str(start * ticks))
                    if fresh is second:
                        foreground_test_support.write_argv(proc, child, ["tool"])
                    return reply(fresh)
                with (patch.object(self.client, "result", side_effect=reads) as queries,
                      patch.object(pane_reader, "native_process", return_value=native) as read_native,
                      redirect_stderr(io.StringIO()) as errors):
                    scan = self.client.scan_row_panes(staff.snapshot(), [pane])
                self.assertEqual(queries.call_count, 2)
                if start == 101:
                    self.assertFalse(scan.found)
                    self.assertTrue(scan.unknown[0].changing)
                    self.assertEqual(errors.getvalue(), "")
                    read_native.assert_not_called()
                elif fresh is first:
                    self.assertFalse(scan.found)
                    self.assertIn(reason, errors.getvalue())
                    read_native.assert_not_called()
                else:
                    self.assertEqual(scan, herdr.RowPaneScan({self.rows["worker"].id: [pane]}, []))
                    self.assertEqual(errors.getvalue(), "")
                    read_native.assert_called_once_with(leader, "codex", current)

    def test_mac_layout_scan_uses_the_active_worker_launch_when_argv_and_environment_are_unreadable(self) -> None:
        configuration = self.root / "configuration"
        _ = write_config_fixture(configuration / "shutdown.conf", "start_seconds=20\n")
        _ = write_config_fixture(configuration / "direct.conf", "pane_agent_start_seconds=90\n")
        pid = 991002
        pane: dict[str, object] = dict(self.client.tabs[2])
        self.client.missing_argv = {"p2"}
        info = DARWIN_BSD_INFO()
        info.pbi_pgid = pid
        info.pbi_start_tvsec = 100
        worker = self.rows["worker"]
        record = staff.snapshot()

        def observe_start(*_arguments: object, **_options: object) -> herdr.PromptSubmissionNotRequired:
            with patch.object(time, "time", return_value=130):
                scan = self.client.scan_row_panes(record, [pane])
            self.assertEqual(scan.unknown, [herdr.UnknownPane("p2", "t1", "starting", starting=True)])
            self.assertEqual(errors.getvalue(), "")
            with patch.object(time, "time", return_value=190):
                expired = self.client.scan_row_panes(record, [pane])
            self.assertFalse(expired.unknown[0].starting)
            self.assertIn("agent argv is unavailable", errors.getvalue())
            _ = errors.truncate(0)
            _ = errors.seek(0)
            return herdr.PromptSubmissionNotRequired()

        with (patch.dict(os.environ, {**config_environment(configuration), "HERDR_PLATFORM": "darwin",
                                     "HERDR_PANE_RECORD_DIR": str(self.root / "launch-records")}),
              patch.object(pane_reader, "darwin_process_bsd_info", return_value=info),
              patch.object(pane_reader, "process_environment", side_effect=PermissionError("process argv unavailable")),
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(herdr, "trust_claude_launch"), patch.object(self.client, "run_in_pane"),
              patch.object(herdr, "start_agent", side_effect=observe_start) as launch,
              patch.object(time, "time", return_value=100), redirect_stderr(io.StringIO()) as errors):
            _ = herdr.launch_prepared_agent(self.client.session, herdr.ExistingPane("p2", "terminal-2"),
                herdr.PreparedAgentEnvironment(self.root, {"UNIT_TEAM_ROLE": "worker"}), "claude", [],
                herdr.NoOpeningPrompt(), 90_000, agent=worker.name, client=self.client)
            launch.assert_called_once()
            with patch.object(time, "time", return_value=130):
                scan = self.client.scan_row_panes(record, [pane])
            self.assertFalse(scan.unknown[0].starting)
            self.assertIn("agent argv is unavailable", errors.getvalue())

    def test_transfer_continues_for_a_proved_tab_and_keeps_an_unknown_tab(self) -> None:
        unknown = dict(self.client.tabs[2])
        self.client.unknown.add(unknown["pane_id"])

        with redirect_stderr(io.StringIO()) as errors:
            self.assertTrue(self.client.move_row_tabs(self.rows["unit"].id))

        moved = [pane for pane in self.client.tabs if pane["terminal_id"] != unknown["terminal_id"]]
        self.assertEqual({pane["workspace_id"] for pane in moved}, {"w2"})
        self.assertEqual(next(pane for pane in self.client.tabs
                              if pane["terminal_id"] == unknown["terminal_id"]), unknown)
        self.assertEqual(len(self.client.scans), 1)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        for text in (unknown["pane_id"], unknown["tab_id"], "private process facts are unavailable"):
            self.assertIn(text, errors.getvalue())

    def test_moved_unit_takes_its_alphabetical_place_with_a_saved_tab_order(self) -> None:
        parent = self.rows["parent"]
        alpha = fixture_member("unit", name="alpha", parent=parent.id)
        zulu = fixture_member("unit", name="zulu", parent=parent.id)
        other = fixture_member("worker", name="another-tab", parent=parent.id)
        source = dict(self.client.tabs[0])
        for saved_order in (False, True):
            with self.subTest(saved_order=saved_order):
                self.client.tabs = [dict(source)]
                self.assert_moved_unit_order((parent, alpha, zulu, other),
                    [parent, alpha, self.rows["unit"], zulu, other], saved_order=saved_order)

    def test_moved_unit_takes_its_place_past_a_saved_worker_tab(self) -> None:
        parent = self.rows["parent"]
        alpha = fixture_member("unit", name="alpha", parent=parent.id)
        bravo = fixture_member("unit", name="bravo", parent=parent.id)
        zulu = fixture_member("unit", name="zulu", parent=parent.id)
        worker = fixture_member("worker", name="review", parent=bravo.id)
        self.assert_moved_unit_order((parent, alpha, worker, bravo, zulu),
            [parent, alpha, worker, bravo, self.rows["unit"], zulu], saved_order=True)

    def assert_moved_unit_order(self, members: tuple[staff.StaffRow, ...], expected: list[staff.StaffRow],
                                *, saved_order: bool) -> None:
        parent = self.rows["parent"]
        initial = [dict(self.client.tabs[0])]
        for index, member in enumerate(members, 1):
            initial.append({"pane_id": f"destination-p{index}", "tab_id": f"destination-t{index}",
                "workspace_id": "w2", "label": member.name, "session_id": member.current_session,
                "terminal_id": f"destination-terminal-{index}"})
        self.client.tabs = [dict(pane) for pane in initial]
        self.client.focused_pane = "p0"
        saved = herdr.SavedLayout(at=time.time(), workspaces=[])
        if saved_order:
            saved["workspaces"] = [
                herdr.SavedSpace(name="old-production", seen=time.time(), tabs=[
                    herdr.SavedMemberTab(staff_id=self.rows["unit"].id, seen=time.time())]),
                herdr.SavedSpace(name=parent.name, seen=time.time(), tabs=[
                    herdr.SavedMemberTab(staff_id=member.id, seen=time.time())
                    for member in members])]
        path = herdr.layout_path("fixture")
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps(saved))

        self.assertTrue(self.client.move_row_tabs(self.rows["unit"].id))

        self.assertEqual([tab["label"] for tab in self.client.listed("tab", "--workspace", "w2")],
                         [member.name for member in expected])
        destination = next(space for space in herdr.saved_layout("fixture")["workspaces"]
                           if space["name"] == parent.name)
        if saved_order:
            self.assertEqual([tab["staff_id"] for tab in destination["tabs"]],
                             [member.id for member in expected]
                             + [self.rows[key].id for key in ("split", "stopped", "worker")])
        self.assert_complete_rerun()

    def test_record_layout_binds_the_native_row_instead_of_a_stale_mark(self) -> None:
        self.client.tabs = self.client.tabs[:1]
        self.client.tabs[0]["mark"] = self.rows["stopped"].current_session

        self.client.record_layout()

        self.assertEqual(self.bindings(), [("new-production", self.rows["unit"].id)])

        with self.subTest(saved_owner="another process now uses its terminal"):
            stale = self.rows["stopped"]
            path = herdr.layout_path("fixture")
            _ = path.write_text(json.dumps({"at": time.time(), "workspaces": [{
                "name": "old-production", "seen": time.time(), "tabs": [{
                    "staff_id": stale.id, "seen": time.time()}]}]}))
            self.client.record_layout()
            self.assertEqual(self.client.saved_row_tab(stale.id, stale.name, self.rows["parent"].name),
                             herdr.NewTab(self.rows["parent"].name, stale.name))

    def test_record_layout_does_not_bind_a_mark_without_a_native_process(self) -> None:
        self.client.tabs = self.client.tabs[:1]
        self.client.tabs[0]["mark"] = self.rows["unit"].current_session
        del self.client.tabs[0]["session_id"]

        self.client.record_layout()

        self.assertEqual(self.bindings(), [])

    def test_record_layout_keeps_the_saved_place_when_pane_evidence_is_unknown(self) -> None:
        self.client.tabs = self.client.tabs[:2]
        self.client.tabs[0]["mark"] = self.rows["unit"].current_session
        self.client.tabs[1]["mark"] = self.rows["stopped"].current_session
        self.client.unknown.add(self.client.tabs[1]["pane_id"])
        saved = herdr.SavedSpace(name="remembered", seen=time.time(), tabs=[
            herdr.SavedMemberTab(staff_id=self.rows["stopped"].id, seen=time.time())])
        path = herdr.layout_path("fixture")
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps(herdr.SavedLayout(at=time.time(), workspaces=[saved])))
        record = staff.StaffSnapshot(tuple(row for row in staff.snapshot().rows if row.id != self.rows["stopped"].id))

        with redirect_stderr(io.StringIO()) as errors:
            self.client.record_layout(record=record)

        self.assertEqual(self.bindings(), [("remembered", self.rows["stopped"].id), ("new-production", self.rows["unit"].id)])
        self.assertEqual(herdr.saved_layout("fixture")["workspaces"][0], saved)
        self.assertIn("pane evidence is unknown", errors.getvalue())

    def test_unknown_pane_evidence_keeps_old_workspace_and_tab_bindings(self) -> None:
        self.client.tabs = self.client.tabs[:2]
        self.client.tabs[1]["session_id"] = self.rows["stopped"].current_session
        self.client.unknown.add(self.client.tabs[1]["pane_id"])
        now = time.time()
        old = now - herdr.LAYOUT_KEEP_SECONDS - 1
        remembered = herdr.SavedSpace(name="remembered", seen=old, tabs=[
            herdr.SavedMemberTab(staff_id=self.rows["worker"].id, seen=old)])
        stopped = herdr.SavedMemberTab(staff_id=self.rows["stopped"].id, seen=old)
        saved = herdr.SavedLayout(at=old, workspaces=[remembered,
            herdr.SavedSpace(name="old-production", seen=old, tabs=[
                herdr.SavedMemberTab(staff_id=self.rows["unit"].id, seen=old), stopped])])
        path = herdr.layout_path("fixture")
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps(saved))

        with redirect_stderr(io.StringIO()) as errors:
            self.client.record_layout()

        result = herdr.saved_layout("fixture")
        self.assertEqual(self.bindings(), [("remembered", self.rows["worker"].id),
            ("old-production", self.rows["unit"].id), ("old-production", self.rows["stopped"].id)])
        self.assertEqual(result["workspaces"][0], remembered)
        self.assertEqual(result["workspaces"][1]["tabs"][1], stopped)
        self.assertGreaterEqual(result["workspaces"][1]["tabs"][0]["seen"], now)
        self.assertIn("pane evidence is unknown", errors.getvalue())
        self.assertIn("row placement retained", errors.getvalue())

    def test_known_pane_evidence_expires_old_workspace_and_tab_bindings(self) -> None:
        self.client.tabs = self.client.tabs[:2]
        del self.client.tabs[1]["session_id"]
        now = time.time()
        old = now - herdr.LAYOUT_KEEP_SECONDS - 1
        saved = herdr.SavedLayout(at=old, workspaces=[
            herdr.SavedSpace(name="remembered", seen=old, tabs=[
                herdr.SavedMemberTab(staff_id=self.rows["worker"].id, seen=old)]),
            herdr.SavedSpace(name="old-production", seen=old, tabs=[
                herdr.SavedMemberTab(staff_id=self.rows["unit"].id, seen=old),
                herdr.SavedMemberTab(staff_id=self.rows["stopped"].id, seen=old)])])
        path = herdr.layout_path("fixture")
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps(saved))

        with redirect_stderr(io.StringIO()) as errors:
            self.client.record_layout()

        self.assertEqual(self.bindings(), [("new-production", self.rows["unit"].id)])
        tabs = herdr.saved_layout("fixture")["workspaces"][0]["tabs"]
        for tab in tabs:
            self.assertGreaterEqual(tab["seen"], now)
        self.assertEqual(errors.getvalue(), "")

    def test_transfer_preserves_shared_tabs_separate_tabs_and_nested_grid_splits(self) -> None:
        initial = [dict(pane) for pane in self.client.tabs]
        for grid in (False, True):
            with self.subTest(grid=grid):
                self.client.tabs = [dict(pane) for pane in initial]
                self.client.focused_pane = "p1"
                if grid:
                    self.client.tabs.append({**initial[0], "pane_id": "p3", "terminal_id": "terminal-3",
                                             "session_id": self.rows["stopped"].current_session})
                    self.client.tabs[2]["tab_id"] = "t0"
                    self.client.trees["t0"] = split_tree("right", 0.4, split_tree("down", 0.3, "p0", "p1"),
                                                      split_tree("down", 0.7, "p2", "p3"))
                terminals = {pane["terminal_id"] for pane in self.client.tabs}
                before = self.staff_file.read_bytes()
                self.assertTrue(self.client.move_row_tabs(self.rows["unit"].id))
                self.assertEqual({pane["workspace_id"] for pane in self.client.tabs}, {"w2"})
                panes = {pane["terminal_id"]: pane for pane in self.client.tabs}
                self.assertEqual(panes["terminal-0"]["tab_id"], panes["terminal-1"]["tab_id"])
                self.assertEqual(panes["terminal-0"]["tab_id"] == panes["terminal-2"]["tab_id"], grid)
                ids = [panes[f"terminal-{index}"]["pane_id"] for index in range(4 if grid else 3)]
                expected = (split_tree("right", 0.4, split_tree("down", 0.3, ids[0], ids[1]),
                                       split_tree("down", 0.7, ids[2], ids[3])) if grid else split_tree("right", 0.3, ids[0], ids[1]))
                self.assertEqual(self.client.trees[panes["terminal-0"]["tab_id"]], expected)
                if grid:
                    self.assertEqual(len({pane["tab_id"] for pane in self.client.tabs}), 1)
                focused = next(pane for pane in self.client.tabs if pane["pane_id"] == self.client.focused_pane)
                self.assertEqual(focused["tab_id"], panes["terminal-1"]["tab_id"])
                self.assertEqual({pane["terminal_id"] for pane in self.client.tabs}, terminals)
                self.assertFalse({"p0", "p1", "p2", "p3"} & {pane["pane_id"] for pane in self.client.tabs})
                self.assertCountEqual(self.bindings(), [(self.rows["parent"].name, row.id)
                                      for row in self.rows.values() if row.kind != "showrunner"])
                self.assertEqual(self.staff_file.read_bytes(), before)
                self.assertEqual([tab["label"] for tab in self.client.listed("tab", "--workspace", "w2")],
                                 [self.rows["unit"].name] if grid else [self.rows["unit"].name, self.rows["worker"].name])
                self.assertFalse(any(command[:2] in (("pane", "close"), ("agent", "start"), ("tab", "close"))
                                     for command in self.client.commands))
                self.assert_complete_rerun()

        for destination in ("native parent", "retained sibling shell"):
            with self.subTest(destination=destination):
                case = RowTabTests()
                case.setUp()
                try:
                    case.client.created_workspaces.clear()
                    parent = case.rows["parent"]
                    case.client.tabs.append({"pane_id": "parent-pane", "tab_id": "parent-tab", "workspace_id": "w2",
                        "label": "misleading parent title", "pane_label": "parent", "terminal_id": "parent-terminal"})
                    if destination == "native parent":
                        case.client.tabs[-1]["session_id"] = parent.current_session
                    else:
                        sibling = fixture_member("worker", name="destination-sibling", parent=parent.id)
                        launch = pane_launch.launch("parent-pane", sibling.id, str(case.root), {}, ["claude"])
                        pane_launch.write(pane_launch.record_directory() / "fixture.json", launch)
                    self.assertTrue(case.client.move_row_tabs(case.rows["unit"].id))
                    self.assertEqual({pane["workspace_id"] for pane in case.client.tabs}, {"w2"})
                    self.assertFalse(any(command[:2] == ("workspace", "create") for command in case.client.commands))
                finally:
                    case.doCleanups()

    def test_transfer_restores_the_focused_tab_with_the_supported_command(self) -> None:
        self.client.tabs = self.client.tabs[:2]
        self.assertTrue(self.client.move_row_tabs(self.rows["unit"].id))
        moved = next(pane for pane in self.client.tabs if pane["terminal_id"] == "terminal-1")
        self.assertEqual(moved["workspace_id"], "w2")
        self.assertIn(("tab", "focus", moved["tab_id"]), self.client.commands)
        focused = next(pane for pane in self.client.tabs if pane["pane_id"] == self.client.focused_pane)
        self.assertEqual(focused["tab_id"], moved["tab_id"])

    def test_focus_restore_failure_keeps_the_tab_move_result(self) -> None:
        self.client.tabs = self.client.tabs[:2]
        with self.refused_command("run", ("tab", "focus"), "private focus failure\nsecond line") as errors:
            self.assertTrue(self.client.move_row_tabs(self.rows["unit"].id))
        self.assertEqual(self.client.tabs[0]["workspace_id"], "w2")
        self.assertIn((self.rows["parent"].name, self.rows["unit"].id), self.bindings())
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn("focus restore failed: private focus failure second line", errors.getvalue())

    def test_unknown_native_evidence_writes_bindings_and_never_reports_unchanged(self) -> None:
        self.client.tabs = self.client.tabs[:1]
        for missing_argv, foreign in ((False, False), (True, False), (False, True)):
            with self.subTest(missing_argv=missing_argv, foreign=foreign):
                self.client.tabs[0]["session_id"] = self.rows["parent" if foreign else "unit"].current_session
                self.client.unknown = set() if missing_argv else {"p0"}
                self.client.missing_argv = {"p0"} if missing_argv else set()
                if missing_argv:
                    (self.root / "proc/991000/cmdline").unlink(missing_ok=True)
                for _attempt in range(2):
                    with redirect_stderr(io.StringIO()) as errors:
                        self.assertTrue(self.client.move_row_tabs(self.rows["unit"].id))
                    self.assertEqual(self.client.tabs[0]["workspace_id"], "w1")
                    self.assertEqual(len(errors.getvalue().splitlines()), 1)
                    self.assertIn("argv" if missing_argv else "private process facts are unavailable", errors.getvalue())
                    self.assertCountEqual(self.bindings(), [(self.rows["parent"].name, row.id)
                                          for row in self.rows.values() if row.kind != "showrunner"])

    def test_stopped_rows_restart_in_the_new_production_with_only_pane_replies(self) -> None:
        self.client.tabs.clear()

        def result(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
            self.client.require_time(deadline)
            if arguments == ("pane", "list"):
                return {"panes": []}
            raise herdr_types.HerdrFailure(f"unconfigured command: {arguments}")

        with patch.object(self.client, "result", side_effect=result):
            self.assertTrue(self.client.move_row_tabs(self.rows["unit"].id))
            self.assertCountEqual(self.bindings(), [(self.rows["parent"].name, row.id)
                                  for row in self.rows.values() if row.kind != "showrunner"])
            saved = herdr.layout_path("fixture").read_bytes()
            self.assertFalse(self.client.move_row_tabs(self.rows["unit"].id))
            self.assertEqual(herdr.layout_path("fixture").read_bytes(), saved)
        self.assertEqual(self.client.saved_row_tab(self.rows["stopped"].id, self.rows["stopped"].name, "fallback"),
                         herdr.NewTab(self.rows["parent"].name, self.rows["stopped"].name))

    def test_retitle_row_uses_native_sessions_despite_stale_marks_and_duplicate_titles(self) -> None:
        for pane in self.client.tabs[:2]:
            pane["pane_label"] = "old-pane"
        self.client.tabs[1]["session_id"] = self.rows["unit"].current_session
        self.client.tabs[2]["mark"] = self.rows["unit"].current_session
        self.assertTrue(self.client.retitle_row(self.rows["unit"].id))
        renames = [command for command in self.client.commands if command[:2] == ("pane", "rename")]
        self.assertCountEqual(renames, [("pane", "rename", "p0", self.rows["unit"].name),
                                      ("pane", "rename", "p1", self.rows["unit"].name)])
        self.assertEqual(self.client.tabs[2]["label"], "duplicate-old-title")
        self.client.commands.clear()
        self.assertFalse(self.client.retitle_row(self.rows["unit"].id))
        self.assertEqual(self.client.commands, [])

    def test_sort_preserves_worker_columns(self) -> None:
        for unknown in (False, True):
            with self.subTest(unknown=unknown):
                self.client.unknown = {"p1"} if unknown else set()
                with (patch.object(self.client, "result", wraps=self.client.result) as reads,
                      redirect_stderr(io.StringIO()) as errors):
                    before = [(pane["pane_id"], pane["tab_id"], pane["terminal_id"]) for pane in self.client.tabs]
                    _ = self.client.sort_tabs()
                    self.assertCountEqual(before, [(pane["pane_id"], pane["tab_id"], pane["terminal_id"])
                                                  for pane in self.client.tabs])
                    self.client.commands.clear()
                    _ = self.client.sort_tabs()
                    self.assertFalse(any(command[0] == "tab.move" for command in self.client.commands))
                if unknown:
                    self.assertEqual(sum(call.args == ("pane", "process-info", "--pane", "p1")
                                         for call in reads.call_args_list), 2)
                    self.assertEqual(len(errors.getvalue().splitlines()), 2)

    def test_ordering_retry_keeps_split_tabs_and_closes_only_the_placeholder(self) -> None:
        self.assertTrue(self.client.move_row_tabs(self.rows["unit"].id))
        original = {pane["terminal_id"]: (pane["pane_id"], pane["tab_id"]) for pane in self.client.tabs}
        self.client.tabs.reverse()
        created = self.client.add_tab("w2", herdr.LAYOUT_PLACEHOLDER)
        self.client.restore_placeholders.add(pane_reader.json_text(
            pane_reader.json_object(created["root_pane"], "created placeholder")["pane_id"], "placeholder pane id"))
        selected = self.client.focused_pane
        self.client.spaces.append(("w3", "unrelated"))
        _ = self.client.add_tab("w3", "unrelated")
        foreign = self.client.tabs[-1]["pane_id"]
        request = self.client.socket_request

        def refuse(method: str, **params: object) -> dict[str, object]:
            if method == "tab.move":
                self.client.focused_pane, self.client.focused_workspace = foreign, "w3"
                raise herdr_types.HerdrFailure("private order failure")
            return request(method, **params)

        with patch.object(self.client, "socket_request", side_effect=refuse), self.assertRaisesRegex(herdr_types.HerdrFailure, "private order failure"):
            _ = self.client.move_row_tabs(self.rows["unit"].id)
        focused = next(pane for pane in self.client.tabs if pane["pane_id"] == self.client.focused_pane)
        selected_tab = next(pane["tab_id"] for pane in self.client.tabs if pane["pane_id"] == selected)
        self.assertEqual(focused["tab_id"], selected_tab)
        self.assertTrue(next(space for space in self.client.listed("workspace") if space["workspace_id"] == "w2")["focused"])
        self.assertTrue(self.client.move_row_tabs(self.rows["unit"].id))
        self.assertEqual([tab["label"] for tab in self.client.listed("tab", "--workspace", "w2")],
                         [self.rows["unit"].name, self.rows["worker"].name])
        self.assertEqual({pane["terminal_id"]: (pane["pane_id"], pane["tab_id"]) for pane in self.client.tabs if pane["workspace_id"] == "w2"}, original)
        self.assertFalse(any(pane["label"] == herdr.LAYOUT_PLACEHOLDER for pane in self.client.tabs))
        self.assert_complete_rerun()

    def test_an_unrelated_focused_tab_survives_destination_ordering(self) -> None:
        for index, name in enumerate(("zulu", "alpha"), 3):
            row = fixture_member("showrunner", name=name)
            self.client.tabs.append({"pane_id": f"p{index}", "tab_id": f"t{index}", "workspace_id": "w2",
                "label": name, "terminal_id": f"terminal-{index}", "session_id": row.current_session})
        self.client.tabs.append({**self.client.tabs[-2], "pane_id": "p5", "terminal_id": "terminal-5"})
        herdr._write_layout("fixture", herdr.SavedLayout(at=time.time(), workspaces=[herdr.SavedSpace(  # pyright: ignore[reportPrivateUsage]
            name=self.rows["parent"].name, seen=time.time(), tabs=[herdr.SavedMemberTab(staff_id=ident, seen=time.time())
                for ident in [self.rows["unit"].id, self.rows["worker"].id, *layout_row_ids(["alpha", "zulu"])]] )]))
        self.client.focused_pane = "p5"
        self.assertTrue(self.client.move_row_tabs(self.rows["unit"].id))
        focused = next(pane for pane in self.client.tabs if pane["pane_id"] == self.client.focused_pane)
        self.assertEqual(focused["tab_id"], "t3")
        self.assertEqual(next(pane["tab_id"] for pane in self.client.tabs if pane["pane_id"] == "p5"), "t3")
        self.assertEqual([tab["label"] for tab in self.client.listed("tab", "--workspace", "w2")],
                         [self.rows["unit"].name, self.rows["worker"].name, "alpha", "zulu"])
        self.assertTrue(any(command[0] == "tab.move" for command in self.client.commands))

    def test_a_title_failure_is_repaired_on_rerun_without_moving_the_pane_again(self) -> None:
        self.client.tabs = self.client.tabs[:1]
        with self.refused_command("run", ("tab", "rename"), "private rename failure") as errors:
            self.assertTrue(self.client.move_row_tabs(self.rows["unit"].id))
        self.assertIn("private rename failure", errors.getvalue())
        pane_id = self.client.tabs[0]["pane_id"]
        self.client.commands.clear()
        self.assertTrue(self.client.move_row_tabs(self.rows["unit"].id))
        self.assertEqual(self.client.tabs[0]["label"], self.rows["unit"].name)
        self.assertEqual(self.client.tabs[0]["pane_id"], pane_id)
        self.assertFalse(any(command[:2] == ("pane", "move") for command in self.client.commands))
        self.assert_complete_rerun()

    def test_a_missing_destination_is_created_and_the_moved_tabs_are_ordered(self) -> None:
        _ = self.client.spaces.pop()
        self.assertTrue(self.client.move_row_tabs(self.rows["unit"].id))
        workspace = next(ident for ident, name in self.client.spaces if name == self.rows["parent"].name)
        self.assertEqual({pane["workspace_id"] for pane in self.client.tabs}, {workspace})
        self.assertEqual([tab["label"] for tab in self.client.listed("tab", "--workspace", workspace)],
                         [self.rows["unit"].name, self.rows["worker"].name])
        self.assertFalse(any(pane["label"] == herdr.LAYOUT_PLACEHOLDER for pane in self.client.tabs))

    def test_worker_retitle_keeps_the_director_tab_title(self) -> None:
        self.client.tabs[0]["label"] = self.rows["unit"].name
        self.client.tabs[1]["pane_label"] = "old-pane"
        self.assertTrue(self.client.retitle_row(self.rows["split"].id))
        self.assertEqual(self.client.tabs[1]["pane_label"], "director-split")
        self.assertEqual(self.client.tabs[0]["label"], self.rows["unit"].name)
        self.assertFalse(any(command[:2] == ("tab", "rename") for command in self.client.commands))
        self.assertFalse(self.client.retitle_row(self.rows["split"].id))

    def test_rerun_repairs_a_worker_tab_title_and_keeps_the_shared_director_title(self) -> None:
        self.assertTrue(self.client.move_row_tabs(self.rows["unit"].id))
        worker = next(pane for pane in self.client.tabs if pane["terminal_id"] == "terminal-2")
        self.client.tabs.append({**worker, "pane_id": "shell", "terminal_id": "shell-terminal"})
        del self.client.tabs[-1]["session_id"]
        for pane in self.client.tabs:
            pane["label"] = "stale title"
        self.assertTrue(self.client.move_row_tabs(self.rows["unit"].id))
        self.assertEqual([tab["label"] for tab in self.client.listed("tab", "--workspace", "w2")],
                         [self.rows["unit"].name, self.rows["worker"].name])
        self.assertFalse(self.client.move_row_tabs(self.rows["unit"].id))

    def test_an_interrupted_rebuild_names_the_tab_and_panes_left_in_the_source(self) -> None:
        self.client.tabs = self.client.tabs[:2]
        with self.refused_command("result", ("pane", "move"), "private split failure", option="--tab") as errors:
            self.assertTrue(self.client.move_row_tabs(self.rows["unit"].id))
        self.assertEqual({pane["workspace_id"] for pane in self.client.tabs}, {"w1", "w2"})
        for text in ("t0", "p1", "split", "private split failure"):
            self.assertIn(text, errors.getvalue())
        self.assertFalse(any(command[:2] in (("pane", "close"), ("agent", "start")) for command in self.client.commands))

    def test_zoom_and_unchanged_moves_keep_bindings_without_claiming_success(self) -> None:
        self.client.tabs = self.client.tabs[:1]
        result = self.client.result
        def unchanged(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
            if arguments[:2] == ("pane", "move"):
                return {"move_result": {"changed": False, "reason": "private refusal"}}
            return result(*arguments, deadline=deadline)
        for zoomed, message in ((True, "tab is zoomed; unzoom it and run again"), (False, "private refusal")):
            with self.subTest(zoomed=zoomed):
                self.client.zoomed = {"t0"} if zoomed else set()
                with patch.object(self.client, "result", side_effect=unchanged), redirect_stderr(io.StringIO()) as errors:
                    self.assertTrue(self.client.move_row_tabs(self.rows["unit"].id))
                self.assertIn(message, errors.getvalue())
                self.assertEqual(self.client.tabs[0]["workspace_id"], "w1")
                self.assertIn((self.rows["parent"].name, self.rows["unit"].id), self.bindings())
                self.assertFalse(any(command[:2] == ("pane", "move") for command in self.client.commands))


@final
class SavedLayoutTests(unittest.TestCase):
    """A restart puts every session back in its saved workspace and tab, in the saved order (user, 2026-10-21)."""

    BEFORE: list[tuple[str, list[str]]] = [
        ("mail", ["postmaster", "ups"]),
        ("cargo-liner", ["cargo-liner", "berth", "tile"]),
        ("hana", ["hana", "assembly", "widget"]),
        ("fps", ["performance", "benchmark", "frame-cost", "metrics-gathering"]),
        ("natedev", ["natedev", "accounts", "herdr", "unit-board"]),
        ("sdlc", ["sdlc", "roles"]),
        ("cargo-liner-style", ["cargo-liner-style", "names"]),
    ]

    def __init__(self, method: str = "runTest") -> None:
        super().__init__(method)
        self.root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _ = self.enterContext(patch.object(herdr, "herdr_processes", return_value=[]))
        proc = self.root / "proc"
        task = proc / "42/task/42"
        task.mkdir(parents=True)
        _ = (task / "children").write_text("")
        _ = (proc / "42/stat").write_text("42 (shell) S 1 42 42 1 42 " + "0 " * 13 + "4200\n")
        _ = self.enterContext(patch.object(pane_reader, "_PLATFORM", "linux"))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state"),
            "HOME": str(self.root), "HERDR_BIN": MISSING_HERDR_BIN, "HERDR_PROC": str(proc),
            "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions")})))
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        self.enterContext(fake_unit_host.private_process_registry())

    def running(self) -> LayoutHerdr:
        client = LayoutHerdr()
        for space, titles in self.BEFORE:
            for title in titles:
                _ = client.open_tab(space, title, "/repo", {})
        return client

    def test_launch_ignores_an_unreadable_identity_in_another_rows_retained_pane(self) -> None:
        owner = unit_membership("natedev", "report")
        _ = unit_membership("natedev", "accounts")
        client = LayoutHerdr()
        pane = client.open_tab("natedev", owner.name, str(self.root), {})
        tab = next(tab for tab in client.tabs if tab["pane_id"] == pane)
        _ = tab.pop("session_id")
        entry = pane_launch.launch(pane, owner.current_session, str(self.root), {}, ["claude"])
        pane_launch.save(pane_launch.record_directory() / "fixture.json", {pane: entry})
        record = staff.initial_snapshot()
        with herdr.pane_evidence_run():
            panes = client.listed("pane")
            cached = client.scan_row_panes(record, panes)
            self.assertEqual(cached, herdr.RowPaneScan({}, []))
            tab["session_id"] = owner.current_session
            with (patch.object(pane_reader, "read_foreground_pane_owner",
                               side_effect=pane_reader.NativeRegistryUnavailable("pid 992000: native registry identity is unavailable")) as decoded,
                  patch.object(client, "run_in_pane"),
                  patch.object(herdr, "start_agent", return_value=herdr.PromptSubmissionNotRequired()) as started):
                result = herdr.launch_prepared_agent("fixture", herdr.NewTab("natedev", "accounts"),
                    herdr.PreparedAgentEnvironment(self.root, {}), "codex", [], herdr.NoOpeningPrompt(),
                    5000, agent="accounts", client=client)
                self.assertGreater(decoded.call_count, 0)
                started.assert_called_once()
        self.assertNotEqual(result.pane, pane)
        self.assertIsInstance(result.outcome, herdr.PromptSubmissionNotRequired)
        self.assertIn(tab, client.tabs)

    def test_saved_row_tab_uses_the_supplied_fallback_workspace(self) -> None:
        client = LayoutHerdr()
        cases: tuple[tuple[staff.Kind, str, str], ...] = (
            ("showrunner", "production", "production"),
            ("producer", "first-producer", "producers"),
            ("producer", "second-producer", "producers"))
        configuration = self.root / "configuration"
        configuration.mkdir()
        _ = (configuration / "staff.conf").write_text("producer_workspace=producers\n# range: 1..\ndelivery_receipt_days=7\n")
        write_session_retries_fixture(configuration)
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(configuration)})))
        for kind, name, workspace in cases:
            with self.subTest(kind=kind, name=name):
                row = staff.StaffRow(staff.StaffId("missing-row"), kind, name, staff.STAFF_ROOT,
                                    current_session=staff.StaffId("missing-current"))
                record = staff.StaffSnapshot((row,))
                self.assertEqual(client.saved_row_tab(row.id, row.name, herdr.row_workspace(row, record, row.name)),
                                 herdr.NewTab(workspace, name))
        _ = (configuration / "staff.conf").write_text("producer_workspace=crew\n# range: 1..\ndelivery_receipt_days=7\n")
        producer = staff.StaffRow(staff.StaffId("producer-row"), "producer", "custom-producer", staff.STAFF_ROOT,
                                  current_session=staff.StaffId("producer-current"))
        self.assertEqual(client.saved_row_tab(producer.id, producer.name,
                         herdr.row_workspace(producer, staff.StaffSnapshot((producer,)), producer.name)),
                         herdr.NewTab("crew", producer.name))
        self.assertEqual(client.saved_row_tab("missing-row", "unit", "production"),
                         herdr.NewTab("production", "unit"))

        _ = (configuration / "staff.conf").write_text("producer_workspace=producers\n# range: 1..\ndelivery_receipt_days=7\n")
        owner = fixture_member("producer", name="owner")
        other = fixture_member("producer", name="other-owner")
        for case, binding, native, launch_owner in (
                ("matching shell", True, "", owner),
                ("matching receipt", False, "", owner),
                ("matching native", False, owner.current_session, owner),
                ("foreign native", True, other.current_session, owner),
                ("foreign launch", True, owner.current_session, other),
                ("old workspace title", True, owner.current_session, owner),
                ("missing pane title", True, owner.current_session, owner),
                ("reused pane", False, "", owner)):
            with self.subTest(case=case):
                client = LayoutHerdr("producer-reuse")
                client.spaces = [("w1", "producers")]
                _ = client.add_tab("w1", owner.name)
                shell = client.tabs[0]
                if case in {"old workspace title", "missing pane title"}:
                    client.spaces = [("w1", "old-workspace-title"), ("w2", "producers")]
                    shell["label"] = "old-producer-title" if case == "old workspace title" else ""
                _ = shell.pop("session_id", None)
                if native:
                    shell["session_id"] = native
                shell["terminal_id"] = "current-terminal" if binding else "replacement-terminal"
                entry = pane_launch.launch(shell["pane_id"], launch_owner.id, str(self.root), {},
                                           ["claude", "--resume", launch_owner.current_session])
                pane_launch.write(pane_launch.record_directory() / f"{client.session}.json", entry)
                receipt = pane_launch.record_directory() / f".producer-admission-{owner.name}"
                receipt.unlink(missing_ok=True)
                if case == "matching receipt":
                    write_text_atomic(receipt, json.dumps({"pane": shell["pane_id"], "terminal": shell["terminal_id"]}))
                herdr._write_layout(client.session, herdr.SavedLayout(at=time.time(), workspaces=[  # pyright: ignore[reportPrivateUsage]
                    herdr.SavedSpace(name="producers", seen=time.time(), tabs=[herdr.SavedMemberTab(
                        staff_id=owner.id, seen=time.time())])]))
                destination = client.producer_row_tab(owner.id, owner.name, "producers", record=staff.snapshot())
                expected = (herdr.ExistingPane(shell["pane_id"], shell["terminal_id"])
                            if case in {"matching shell", "matching receipt", "reused pane", "matching native"} else herdr.NewTab("producers", owner.name))
                self.assertEqual(destination, expected)
                self.assertEqual(client.producer_pane(shell["pane_id"], owner.id, "producers", record=staff.snapshot()),
                                 case in {"matching shell", "matching receipt", "matching native", "reused pane"})

    def test_remember_row_tab_moves_its_saved_binding_to_the_new_workspace(self) -> None:
        client = LayoutHerdr()
        client.spaces = [("w-a", "workspace-a"), ("w-b", "workspace-b")]
        _ = client.add_tab("w-a", "moving-row")
        row_id = layout_row_ids(["moving-row"])[0]
        client.remember_row_tab(row_id, client.tabs[0]["pane_id"])
        self.assertEqual([(space["name"], tab["staff_id"])
                          for space in herdr.saved_layout("fixture")["workspaces"] for tab in space["tabs"]],
                         [("workspace-a", row_id)])

        client.tabs[0].update(workspace_id="w-b", tab_id="tab-b", pane_id="pane-b")
        parent = fixture_member("showrunner", name="workspace-b")
        _ = staff.move(staff.StaffId(row_id), staff.ReportsTo(parent.id))
        client.remember_row_tab(row_id, "pane-b")

        self.assertEqual([(space["name"], tab["staff_id"])
                          for space in herdr.saved_layout("fixture")["workspaces"] for tab in space["tabs"]],
                         [("workspace-b", row_id)])
        self.assertEqual(client.saved_row_tab(row_id, "moving-row", "fallback"),
                         herdr.ExistingPane("pane-b", "terminal-p2"))

    def test_remember_row_tab_keeps_a_pending_row_before_the_restarted_row(self) -> None:
        client = LayoutHerdr()
        client.spaces = [("w1", "workspace")]
        for name in ("pending", "restarted", "other"):
            _ = client.add_tab("w1", name)
        client.record_layout()
        expected = layout_row_ids(["pending", "restarted", "other"])
        del client.tabs[0]

        client.remember_row_tab(expected[1], client.tabs[0]["pane_id"])

        self.assertEqual([tab["staff_id"] for tab in herdr.saved_layout("fixture")["workspaces"][0]["tabs"]],
                         expected)

    def test_retained_removed_units_and_wrapped_parents_do_not_classify_tabs_as_current_staff(self) -> None:
        retired = unit_membership("current", "retired")
        old_child = unit_membership("wrapped", "child")
        _ = staff.set_worktree(retired.id, staff.RemovedWorktree("natedev", self.root / "retired"), expected=retired.worktree)
        assert isinstance(old_child.parent, staff.ReportsTo)
        _ = staff.set_doc(old_child.parent.id, staff.WrappedDoc("natedev", self.root / "archive.md"))
        active = unit_membership("current", "live-unit")
        classifier = herdr.UnitTabClassifier(staff.snapshot())
        for identity in (retired.current_session, old_child.current_session, fixture_runtime_id("unowned-pane")):
            with self.subTest(identity=identity):
                conversation = pane_launch.ProvedPaneConversation(identity, "claude", 1)
                self.assertIsInstance(classifier.classify(conversation), herdr.OtherTab)
        conversation = pane_launch.ProvedPaneConversation(active.current_session, "claude", 1)
        selected = classifier.classify(conversation)
        self.assertIsInstance(selected, herdr.UnitTab)
        assert isinstance(selected, herdr.UnitTab)
        self.assertEqual(selected.row.id, active.id)

    def test_session_names_restore_saved_tab_order_and_resolve_each_pane(self) -> None:
        old = LayoutHerdr()
        for key in ("sdlc", "zulu", "alpha"):
            _ = old.open_tab("sdlc", key, "/repo", {})
        order = [tab["pane_label"] for tab in old.tabs]
        self.assertEqual([tab["staff_id"] for tab in herdr.saved_layout("fixture")["workspaces"][0]["tabs"]], layout_row_ids(order))

        fresh = LayoutHerdr()
        for key in reversed(order):
            _ = fresh.open_tab("sdlc", key, "/repo", {})
        self.assertEqual([tab["pane_label"] for tab in fresh.tabs], order)
        for tab in fresh.tabs:
            key = tab["pane_label"]
            self.assertEqual(tab["label"], key)
            self.assertTrue(herdr.attach_hint("sdlc", key).endswith("tab " + key))
        self.assertEqual([tab["staff_id"] for tab in herdr.saved_layout("fixture")["workspaces"][0]["tabs"]], layout_row_ids(order))

    def test_showrunner_unit_director_and_plain_tabs_and_panes_take_the_session_name(self) -> None:
        client = LayoutHerdr()
        cases: tuple[tuple[str, str, dict[str, str]], ...] = (
            ("control", "control", {}),
            ("control", "roles", {('' + 'SHOWRUNNER_' + 'UNIT'): "sdlc", ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "roles"}),
            ("scratch", "scratch", {}))
        for space, name, environment in cases:
            with self.subTest(session=name):
                pane = client.open_tab(space, name, "/repo", environment)
                tab = next(tab for tab in client.tabs if tab["pane_id"] == pane)
                self.assertEqual(tab["label"], name)
                self.assertEqual(tab["pane_label"], name)
                for added in (" · ", "sdlc", "showrunner", "unit director"):
                    self.assertNotIn(added, tab["label"])

    def test_a_reboot_restart_in_any_order_brings_back_every_workspace_and_tab_in_place(self) -> None:
        self.assertEqual(self.running().layout(), self.BEFORE)
        launches = [(space, title) for space, titles in self.BEFORE for title in titles]
        for seed in range(5):
            with self.subTest(seed=seed):
                import random
                random.Random(seed).shuffle(launches)
                fresh = LayoutHerdr()
                fresh.prepare_restore_workspaces(frozenset(space for space, _ in self.BEFORE))
                for space, title in launches:
                    _ = fresh.open_tab(space, title, "/repo", {})
                self.assertEqual(fresh.layout(), self.BEFORE)

        with self.subTest(displays="renamed workspaces and misleading tab titles"):
            old = self.running()
            old.spaces = [(space[0], f"renamed-{index}") for index, space in enumerate(old.spaces)]
            for index, tab in enumerate(old.tabs):
                tab["label"] = f"misleading-{index}"
            herdr.layout_path("fixture").unlink()
            old.record_layout()
            fresh = LayoutHerdr()
            fresh.prepare_restore_workspaces(frozenset(space for space, _ in self.BEFORE))
            for space, title in reversed(launches):
                _ = fresh.open_tab(space, title, "/repo", {})
            self.assertEqual(fresh.layout(), self.BEFORE)

        with self.subTest(launch="prepared launches use the client that reserves the workspaces"):
            fresh = LayoutHerdr()
            fresh.prepare_restore_workspaces(frozenset(space for space, _ in self.BEFORE))
            with (layout_codex_launch(self.root) as configured,
                  patch.object(fresh, "run_in_pane"),
                  patch.object(herdr, "start_agent", return_value=herdr.PromptSubmissionNotRequired())):
                for space, title in reversed(launches):
                    _ = herdr.launch_prepared_agent("fixture", herdr.NewTab(space, title),
                        herdr.PreparedAgentEnvironment(self.root, {}), "codex", [],
                        herdr.NoOpeningPrompt(), 5000, agent=title, client=fresh, configured=configured)
            self.assertEqual([name for _, name in fresh.spaces], [space for space, _ in self.BEFORE])
            fresh.close_restore_placeholders()
            self.assertEqual(fresh.layout(), self.BEFORE)

        with self.subTest(launch="unrelated removed member"):
            client = self.running()
            entry: pane_launch.StaffPaneLaunch = {
                "staff_id": "retired-member", "pane_id": "retired-pane", "model": "",
                "remote_control": False, "environment": {}, "flags_read": True, "written_at": "2026-11-02T12:00:00Z"}
            pane_launch.save(pane_launch.record_directory() / "fixture.json", {entry["pane_id"]: entry}, record=staff.StaffSnapshot(()))
            client.prepare_restore_workspaces(frozenset(space for space, _ in self.BEFORE))
            self.assertEqual(client.layout(), self.BEFORE)

        with self.subTest(launch="retained shell with a null terminal id"):
            client = LayoutHerdr("shell-workspace")
            space = "shell-owner"
            client.spaces = [("w1", space)]
            _ = client.add_tab("w1", space)
            shell = client.tabs[0]
            session = shell.pop("session_id")
            owner = staff.initial_snapshot().by_current_session(session)
            assert owner is not None
            fake_unit_host.process(os.environ, 42, 1, ["zsh"], {"CLAUDE_CODE_SESSION_ID": session})
            client.spaces = [("w1", "renamed-shell-workspace")]
            now = time.time()
            write_text_atomic(herdr.layout_path(client.session),
                              json.dumps(herdr.SavedLayout(at=now, workspaces=[
                                  herdr.SavedSpace(name=space, seen=now, tabs=[
                                      herdr.SavedMemberTab(staff_id=owner.id, seen=now)])])))
            original = client.result

            def result(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
                if arguments == ("pane", "list"):
                    return {"panes": [dict(shell, terminal_id=None)]}
                return original(*arguments, deadline=deadline)

            with patch.object(client, "result", new=result):
                client.prepare_restore_workspaces(frozenset({space}))
            self.assertEqual(client.layout(), [("renamed-shell-workspace", [space])])

    def test_placeholder_with_a_running_program_survives_cleanup(self) -> None:
        _ = self.running()
        for owned in (True, False):
            with self.subTest(owned=owned):
                fresh = LayoutHerdr()
                if owned:
                    fresh.prepare_restore_workspaces(frozenset({"hana"}))
                else:
                    fresh.spaces.append(("w1", "hana"))
                    _ = fresh.add_tab("w1", herdr.LAYOUT_PLACEHOLDER)
                activity = herdr.PaneRunning(("editor",)) if owned else herdr.PaneAtShell()
                with patch.object(fresh, "pane_activity", return_value=activity):
                    fresh.close_restore_placeholders()
                self.assertEqual(fresh.layout(), [("hana", [herdr.LAYOUT_PLACEHOLDER])])

    def test_a_new_tab_takes_its_a_to_z_place_and_never_passes_the_first_tab(self) -> None:
        client = self.running()
        _ = client.open_tab("natedev", "builds", "/repo", {})
        _ = client.open_tab("fps", "alpha", "/repo", {})
        _ = client.open_tab("natedev", "zebra", "/repo", {})
        shown = dict(client.layout())
        self.assertEqual(shown["natedev"], ["natedev", "accounts", "builds", "herdr", "unit-board", "zebra"])
        self.assertEqual(shown["fps"], ["performance", "alpha", "benchmark", "frame-cost", "metrics-gathering"])


    def test_the_snapshot_keeps_the_row_id_when_its_name_changes(self) -> None:
        from scripts.agents import shutdown

        client = self.running()
        record = staff.initial_snapshot()
        roles = next((row for row in record.rows if row.name == "roles"), None)
        assert roles is not None
        saved_before = herdr.saved_layout("fixture")
        renamed = staff.rename(roles.id, "design")
        tab = next(tab for tab in client.tabs if tab["label"] == "roles")
        _ = client.run("tab", "rename", tab["tab_id"], renamed.name)
        client.label_pane(tab["pane_id"], renamed.name)
        with (patch.object(herdr, "shared_session", return_value="fixture"),
              patch.object(herdr, "Herdr", return_value=client),
              patch.object(herdr, "_record_accounts_page_observation") as record_accounts):
            herdr.save_shared_layout({"other"})
            self.assertEqual(herdr.saved_layout("fixture"), saved_before)
            record_accounts.assert_called_once_with()
            record_accounts.reset_mock()
            herdr.save_shared_layout({"fixture", "other"})
            record_accounts.assert_called_once_with()
        saved = {space["name"]: [tab["staff_id"] for tab in space["tabs"]]
                 for space in herdr.saved_layout("fixture")["workspaces"]}
        self.assertEqual(saved["sdlc"], layout_row_ids(["sdlc", "design"]))
        self.assertEqual(saved["sdlc"][-1], roles.id)
        self.assertIn("design", dict(client.layout())["sdlc"])

        member = next(row for row in staff.initial_snapshot().rows if row.name == "herdr")
        for order, name, interruption, display, expected in (
                (("natedev", "accounts", "herdr", "unit-board"), "zulu", "", "rename",
                 ["natedev", "accounts", "unit-board", "zulu"]),
                (("natedev", "unit-board", "accounts", "zulu"), "aardvark", "", "rename",
                 ["natedev", "aardvark", "unit-board", "accounts"]),
                (("natedev", "unit-board", "aardvark", "accounts"), "yankee", "sort", "rename",
                 ["natedev", "unit-board", "accounts", "yankee"]),
                (("natedev", "yankee", "unit-board", "accounts"), "zebra", "", "pane already renamed",
                 ["natedev", "unit-board", "accounts", "zebra"]),
                (("natedev", "zebra", "unit-board", "accounts"), "zebra", "", "tab restore",
                 ["natedev", "zebra", "unit-board", "accounts"]),
                (("natedev", "zebra", "unit-board", "accounts"), "zulu", "layout save", "rename",
                 ["natedev", "unit-board", "accounts", "zulu"])):
            with self.subTest(order=order, name=name, display=display, interruption=interruption):
                workspace = next(ident for ident, label in client.spaces if label == "natedev")
                others = [tab for tab in client.tabs if tab["workspace_id"] != workspace]
                siblings = [next(tab for tab in client.tabs if tab["label"] == label) for label in order]
                client.tabs = others + siblings
                client.save_layout()
                pane = next(tab for tab in siblings if tab["session_id"] == member.current_session)
                before = {tab["pane_id"]: tab["tab_id"] for tab in client.tabs}
                if display == "tab restore":
                    client.label_pane(pane["pane_id"], "previous")
                else:
                    with patch.object(herdr, "Herdr", return_value=client):
                        member = shutdown.rename_owner(member, name)
                if display == "pane already renamed":
                    client.label_pane(pane["pane_id"], name)
                if interruption == "sort":
                    with patch.object(client, "order_tabs", side_effect=OSError("stopped after the label changes")):
                        with self.assertRaisesRegex(OSError, "stopped after the label changes"):
                            _ = client.retitle(pane["pane_id"], name)
                if interruption == "layout save":
                    replace_file = Path.replace

                    def refuse_layout_save(path: Path, target: str | os.PathLike[str]) -> Path:
                        if Path(target) == herdr.layout_path("fixture"):
                            value = cast(herdr.SavedLayout, json.loads(path.read_text()))
                            saved_space = next(space for space in value["workspaces"] if space["name"] == "natedev")
                            if [tab["staff_id"] for tab in saved_space["tabs"]] == layout_row_ids(expected):
                                raise OSError("private layout save failure")
                        return replace_file(path, target)

                    with patch.object(Path, "replace", refuse_layout_save), redirect_stderr(io.StringIO()):
                        try:
                            _ = client.retitle(pane["pane_id"], name)
                        except OSError:
                            pass
                    client.tabs = others + siblings
                self.assertTrue(client.retitle(pane["pane_id"], name))
                self.assertEqual(dict(client.layout())["natedev"], expected)
                self.assertEqual({tab["pane_id"]: tab["tab_id"] for tab in client.tabs}, before)
                saved_space = next(space for space in herdr.saved_layout("fixture")["workspaces"]
                                   if space["name"] == "natedev")
                self.assertEqual([tab["staff_id"] for tab in saved_space["tabs"]], layout_row_ids(expected))

    def test_without_a_saved_layout_the_showrunner_comes_first_then_a_to_z(self) -> None:
        self.assertEqual(herdr.tab_order("boss", ["delta", "boss", "alpha"], [], set()), [1, 2, 0])

    def test_unit_directors_sort_before_other_tabs_from_their_panes_marks(self) -> None:
        for name in ("mike", "zulu"):
            _ = unit_membership("boss", name)
        client = LayoutHerdr()
        client.spaces.append(("w1", "boss"))
        for title in ("apple", "zulu", "boss", "beta", "mike", "able", "aardvark"):
            _ = client.add_tab("w1", title)
        marks = {('' + 'SHOWRUNNER_' + 'UNIT'): "prod", ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "one"}
        processes = [herdr.HerdrProcess(index, herdr.HerdrPlace(session, tab["pane_id"]), environment, "claude", "/repo")
                     for index, (tab, session, environment) in enumerate((
                         (client.tabs[1], "fixture", marks), (client.tabs[4], "fixture", marks),
                         (client.tabs[5], "fixture", {('' + 'SHOWRUNNER_' + 'UNIT'): "prod"}),
                         (client.tabs[6], "other", marks)))]
        with patch.object(herdr, "herdr_processes", return_value=processes):
            _ = client.order_tabs("w1", herdr.SavedLayout(at=0.0, workspaces=[]))
        self.assertEqual(client.layout(), [("boss", ["boss", "mike", "zulu", "aardvark", "able", "apple", "beta"])])

    def test_new_unit_environment_sorts_before_terminals_before_its_process_starts(self) -> None:
        _ = unit_membership("boss", "zulu")
        client = LayoutHerdr()
        _ = client.open_tab("boss", "boss", "/repo", {})
        _ = client.open_tab("boss", "apple", "/repo", {})
        pane = client.open_tab("boss", "zulu", "/repo", {('' + 'SHOWRUNNER_' + 'UNIT'): "prod", ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "one"})
        self.assertEqual(client.layout(), [("boss", ["boss", "zulu", "apple"])])
        self.assertEqual(next(tab["label"] for tab in client.tabs if tab["pane_id"] == pane), "zulu")
        processes = [herdr.HerdrProcess(1, herdr.HerdrPlace("fixture", pane),
                                       {('' + 'SHOWRUNNER_' + 'UNIT'): "prod", ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "one"}, "claude", "/repo")]
        with patch.object(herdr, "herdr_processes", return_value=processes):
            _ = client.open_tab("boss", "banana", "/repo", {})
            _ = client.open_tab("boss", "aardvark", "/repo", {('' + 'SHOWRUNNER_' + 'UNIT'): "prod"})
        self.assertEqual(client.layout(), [("boss", ["boss", "zulu", "aardvark", "apple", "banana"])])

        alpha = unit_membership("boss", "alpha")
        for case, title, member in (("native starts later", "alpha", alpha.id),
                                    ("misleading title", "zz-display", alpha.id),
                                    ("unowned shell", "alpha", "")):
            with self.subTest(case=case):
                client = LayoutHerdr("pending-" + case.replace(" ", "-"))
                _ = client.open_tab("boss", "boss", "/repo", {})
                _ = client.open_tab("boss", "zulu", "/repo", {})
                expected = ["boss", title, "zulu"] if member else ["boss", "zulu", title]
                def start(name: str, pane: str, kind: str, arguments: list[str],
                          opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt, timeout: int,
                          *, agent: str) -> herdr.PromptSubmissionNotRequired:
                    del name, kind, arguments, opening, timeout, agent
                    self.assertEqual(client.layout(), [("boss", expected)])
                    created = next(tab for tab in client.tabs if tab["pane_id"] == pane)
                    self.assertNotIn("session_id", created)
                    if member:
                        created["session_id"] = alpha.current_session
                    return herdr.PromptSubmissionNotRequired()
                with (layout_codex_launch(self.root) as configured,
                      patch.object(herdr, "Herdr", return_value=client),
                      patch.object(client, "assign_session"),
                      patch.object(client, "run_in_pane"),
                      patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
                      patch.object(herdr, "start_agent", side_effect=start)):
                    launched = herdr.launch_prepared_agent(client.session, herdr.NewTab("boss", title),
                        herdr.PreparedAgentEnvironment(self.root, {}), "codex", [],
                        herdr.NoOpeningPrompt(), 5000, agent=member,
                        configured=configured if member else member_launch.LAUNCH_WITHOUT_STAFF)
                self.assertIsInstance(launched.outcome, herdr.PromptSubmissionNotRequired)

    def test_sort_tabs_uses_staff_identity_and_membership_after_hand_resume_or_transfer(self) -> None:
        for name in ("devtools", "roles", "style", "shutdown", "herdr", "pinned"):
            _ = unit_membership("sdlc", name)
        client = LayoutHerdr()
        client.spaces.extend([("w1", "sdlc"), ("w2", "natedev")])
        for title in ("sdlc", "devtools", "roles", "style", "shutdown", "herdr", "a-terminal", "renamed-tab"):
            _ = client.add_tab("w1", title)
        _ = client.add_tab("w2", "natedev")
        pinned = next(row for row in staff.snapshot().find(kind="unit") if row.name == "pinned")
        client.tabs[7]["session_id"] = pinned.current_session
        # Hand resumes have no marks; a transferred process can retain the old production mark.
        processes = [
            herdr.HerdrProcess(1, herdr.HerdrPlace("fixture", client.tabs[7]["pane_id"]),
                               {"CLAUDE_CODE_SESSION_ID": pinned.id, ('' + 'SHOWRUNNER_' + 'UNIT'): "natedev"}, "claude", "/repo"),
            herdr.HerdrProcess(2, herdr.HerdrPlace("fixture", client.tabs[6]["pane_id"]),
                               {('' + 'SHOWRUNNER_' + 'UNIT'): "sdlc", ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "gone"}, "claude", "/repo"),
        ]
        with patch.object(herdr, "herdr_processes", return_value=processes), \
                patch.object(staff, "snapshot", wraps=staff.snapshot) as reads:
            _ = client.sort_tabs()
        self.assertEqual(reads.call_count, 1)
        self.assertEqual(client.layout(), [
            ("sdlc", ["sdlc", "devtools", "herdr", "renamed-tab", "roles", "shutdown", "style", "a-terminal"]),
            ("natedev", ["natedev"]),
        ])
        self.assertEqual([tab["staff_id"] for tab in herdr.saved_layout("fixture")["workspaces"][0]["tabs"]],
                         layout_row_ids(["sdlc", "devtools", "herdr", "pinned", "roles", "shutdown", "style", "a-terminal"]))

    def test_saved_tab_order_wins_over_unit_groups_and_alphabetical_order(self) -> None:
        titles = ["boss", "apple", "zulu", "mike"]
        saved = [herdr.SavedMemberTab(staff_id=title, seen=100.0) for title in ("boss", "zulu", "apple", "mike")]
        order = herdr.tab_order("boss", titles, saved, {"mike", "zulu"})
        self.assertEqual([titles[index] for index in order], ["boss", "zulu", "apple", "mike"])

    def test_a_new_unit_takes_its_place_past_a_saved_worker_tab(self) -> None:
        titles = ["boss", "a-unit", "worker", "m-unit", "z-unit"]
        saved = [herdr.SavedMemberTab(staff_id=title, seen=100.0) for title in titles[:-1]]
        order = herdr.tab_order("boss", titles, saved, {"a-unit", "m-unit", "z-unit"})
        self.assertEqual([titles[index] for index in order], titles)

    def test_new_units_and_terminals_take_their_places_after_the_first_saved_tab(self) -> None:
        titles = ["performance", "zulu", "apple", "mike", "banana"]
        saved = [herdr.SavedMemberTab(staff_id=title, seen=100.0) for title in titles[:3]]
        order = herdr.tab_order("fps", titles, saved, {"mike", "zulu"})
        self.assertEqual([titles[index] for index in order], ["performance", "mike", "zulu", "apple", "banana"])

    def test_sort_without_saved_order_keeps_a_first_tab_whose_title_differs_from_its_workspace(self) -> None:
        titles = ["performance", "apple", "zulu", "mike"]
        order = herdr.tab_order("fps", titles, [], {"mike", "zulu"})
        self.assertEqual([titles[index] for index in order], ["performance", "mike", "zulu", "apple"])

    def test_a_gone_entry_keeps_its_place_until_it_is_old(self) -> None:
        saved = [herdr.SavedName(name="a", seen=100.0), herdr.SavedName(name="b", seen=100.0),
                 herdr.SavedName(name="c", seen=100.0)]
        self.assertEqual([entry["name"] for entry in herdr.merged_order(saved, ["c", "d"], 200.0)], ["a", "b", "c", "d"])
        late = 100.0 + herdr.LAYOUT_KEEP_SECONDS + 1
        self.assertEqual([entry["name"] for entry in herdr.merged_order(saved, ["c"], late)], ["c"])

        with self.subTest(saved_group="expired and recent workspaces now share one parent"):
            parent = fixture_member("showrunner", name="merged")
            first = fixture_member("worker", name="first", parent=parent.id)
            recent = fixture_member("worker", name="recent", parent=parent.id)
            layout = herdr.SavedLayout(at=late, workspaces=[
                herdr.SavedSpace(name="old", seen=100.0, tabs=[herdr.SavedMemberTab(staff_id=first.id, seen=100.0)]),
                herdr.SavedSpace(name="recent", seen=late - 1, tabs=[herdr.SavedMemberTab(staff_id=recent.id, seen=late - 1)])])
            self.assertEqual(herdr.merged_layout(layout, [], late), herdr.SavedLayout(at=late, workspaces=[
                herdr.SavedSpace(name="merged", seen=late - 1,
                    tabs=[herdr.SavedMemberTab(staff_id=recent.id, seen=late - 1)])]))

    def test_an_unreadable_layout_file_is_an_empty_layout(self) -> None:
        path = herdr.layout_path("fixture")
        path.parent.mkdir(parents=True)
        _ = path.write_text("{not json")
        self.assertEqual(herdr.saved_layout("fixture"), herdr.SavedLayout(at=0.0, workspaces=[]))

    def test_a_partial_restart_keeps_the_place_of_the_sessions_still_to_come(self) -> None:
        _ = self.running()
        fresh = LayoutHerdr()
        fresh.prepare_restore_workspaces(frozenset({"natedev", "hana"}))
        for space, title in (("natedev", "herdr"), ("hana", "widget"), ("natedev", "natedev")):
            _ = fresh.open_tab(space, title, "/repo", {})
        self.assertEqual([space for space, _ in fresh.layout()], ["hana", "natedev"])
        again = LayoutHerdr()
        again.prepare_restore_workspaces(frozenset(space for space, _ in self.BEFORE))
        for space, titles in reversed(self.BEFORE):
            for title in reversed(titles):
                _ = again.open_tab(space, title, "/repo", {})
        self.assertEqual(again.layout(), self.BEFORE)


    def test_failed_restore_removes_only_unfilled_shell_placeholders(self) -> None:
        _ = self.running()
        fresh = LayoutHerdr()
        fresh.prepare_restore_workspaces(frozenset({"hana", "natedev"}))
        _ = fresh.open_tab("natedev", "herdr", "/repo", {})
        fresh.close_restore_placeholders()
        self.assertEqual(fresh.layout(), [("natedev", ["herdr"])])


    def test_late_session_renaming_a_placeholder_survives_cleanup(self) -> None:
        _ = self.running()
        fresh = LayoutHerdr()
        fresh.prepare_restore_workspaces(frozenset({"hana"}))
        def landed(_pane: str) -> herdr.PaneRunning:
            fresh.tabs[0]["label"] = "late-session"
            return herdr.PaneRunning(("claude",))
        with patch.object(fresh, "pane_activity", side_effect=landed):
            fresh.close_restore_placeholders()
        self.assertEqual(fresh.layout(), [("hana", ["late-session"])])




if __name__ == "__main__":
    _ = unittest.main()


class PaneSessionsTests(unittest.TestCase):
    """An exited agent child keeps its name without an argv; the live agent beside it still names the pane."""

    LIVE: dict[str, object] = {"pid": 101, "name": "claude", "argv": ["claude", "--resume", "recorded-id"]}
    EXITED: dict[str, object] = {"pid": 102, "name": "claude"}

    def session(self, *processes: dict[str, object]) -> herdr.ClaudePaneSession:
        observed = pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread("recorded-id"), "fixture-start", {})
        info: dict[str, object] = {"foreground_processes": list(processes)}
        with (tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HERDR_PROC": directory}),
              patch.object(pane_reader, "native_process", return_value=observed)):
            foreground_test_support.write_reply_argv(Path(directory), info)
            session = herdr._pane_session(info, {"pane_id": "w1:p1"})  # pyright: ignore[reportPrivateUsage]
        assert isinstance(session, herdr.ClaudePaneSession)
        return session

    def test_an_exited_agent_child_beside_the_live_agent_is_ignored(self) -> None:
        self.assertEqual(self.session(self.LIVE, self.EXITED), herdr.ClaudePaneSession("recorded-id", 101))
        self.assertEqual(self.session(self.EXITED, self.LIVE), herdr.ClaudePaneSession("recorded-id", 101))

    def test_an_agent_without_an_argv_and_no_live_agent_is_unknown(self) -> None:
        with self.assertRaisesRegex(herdr_types.HerdrFailure, "agent argv is unavailable"):
            _ = self.session(self.EXITED)
