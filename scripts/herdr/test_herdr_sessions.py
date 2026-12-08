"""CLI tests using fake herdr, process ancestry, session records and showrunner state."""

from __future__ import annotations

from scripts.lint.memory_test_support import copy_config_file_fixture
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id
from scripts.herdr import herdr_types

import fcntl
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from scripts.lib import autocompact, models_registry
from scripts.lib.script_envelope import script_prompt

from datetime import datetime, timezone
from typing import TypedDict, cast, override
from unittest.mock import patch

from scripts.herdr import herdr, pane_launch
from scripts.herdr import herdr_sessions
from scripts.herdr.test_herdr import codex_foreground_cases
from scripts.message import sessions, codex_daemon
from scripts.lib.atomic_file import write_text_atomic
from scripts.herdr.fake_herdr import CommandResponse
from scripts.message.sessions import SessionRecord, UnreadableSessionRecord, read_session
from scripts.production import showrunners
from scripts.accounts import accounts
from scripts.accounts.home_test_support import scratch_accounts_config
from scripts.agents import member_launch, remote
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import write_registry
from scripts.production import staff, fake_unit_host
from scripts.message import sessions as runtime_sessions
from scripts.production.staff_test_support import (
    isolated_staff_file, showrunner_relationship, unit_membership, write_staff_launch_accounts,
)


class SessionListReply(TypedDict):
    ok: bool
    result: herdr.SessionListResult


def pane_process_reply(session_id: str = "") -> CommandResponse:
    """Publish an agent registry record when the pane scan first observes it."""
    pid = 998041 if session_id else 998040
    response = CommandResponse(code=0, stdout=json.dumps({"result": {"process_info": {
        "shell_pid": 998040, "foreground_process_group_id": pid,
        "foreground_processes": [{"pid": pid, "name": "claude" if session_id else "zsh",
                                  "argv": ["claude" if session_id else "zsh"]}]}}}))
    if session_id:
        fake_unit_host.process(os.environ, pid, 998040, ["claude"], {})
        registry = runtime_sessions.sessions_dir() / f"{pid}.json"
        registry.parent.mkdir(parents=True, exist_ok=True)
        response["write_files"] = {str(registry): json.dumps({
            "pid": pid, "procStart": "1", "name": "solo", "sessionId": session_id,
            "updatedAt": 1, "messagingSocketPath": ""})}
    return response


def setUpModule() -> None:
    """These fixtures supply Linux proc trees and systemd stand-ins."""
    _ = unittest.enterModuleContext(patch.object(herdr, "_PLATFORM", "linux"))


class HerdrSessionsTests(unittest.TestCase):
    root: Path = Path()
    proc: Path = Path()
    records: Path = Path()
    state: Path = Path()
    responses: Path = Path()
    log: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        self.proc = self.root / "proc"
        self.records = self.root / "sessions"
        self.state = self.root / "state"
        for directory in (self.proc, self.records, self.state):
            directory.mkdir()
        self.responses = self.root / "responses.json"
        self.log = self.root / "commands.jsonl"
        self.enterContext(patch.dict(os.environ, {
            "HERDR_BIN": str(Path(__file__).with_name("fake_herdr.py")),
            "HERDR_PROC": str(self.proc),
            "NOTIFIER_SESSIONS_DIR": str(self.records),
            "NOTIFIER_STATE_DIR": str(self.state),
            "FAKE_HERDR_LOG": str(self.log),
            "FAKE_HERDR_RESPONSES": str(self.responses),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_STATE_HOME": str(self.root / "layout-state"),
        }))
        _ = self.enterContext(fake_unit_host.private_process_registry())
        _ = self.enterContext(patch.object(herdr_sessions, "live_session", side_effect=self.record_is_live))
        _ = self.enterContext(patch.object(sessions, "running_session", side_effect=self.record_is_live))
        _ = self.enterContext(patch.object(runtime_sessions, "running_session", side_effect=self.record_is_live))
        _ = self.enterContext(patch.object(showrunners, "NOTIFIER_STATE_DIR", self.state))
        _ = self.enterContext(patch.object(showrunners, "socket_for", return_value="fake-socket"))
        _ = self.enterContext(patch.object(showrunners, "_session_name", side_effect=self.registered_name))
        _ = self.enterContext(patch.object(showrunners, "user_zone_name", return_value="UTC"))
        self.respond([])

    def test_unknown_codex_requires_a_pane_foreground_group_and_keeps_failed_stat_reads(self) -> None:
        self.server(99, "agents")
        self.process(100, 99, ["zsh"], {})
        for pid in range(101, 109):
            self.process(pid, 100, ["codex"], {"HERDR_PANE_ID": "w1:p1"})
            write_text_atomic(self.proc / str(pid) / "stat",
                f"{pid} (fixture) S 100 {pid} 100 1 {pid} " + "0 " * 14)
        write_text_atomic(self.proc / "101/stat", "101 (fixture) S 100 101 100 0 -1 " + "0 " * 14)
        write_text_atomic(self.proc / "102/stat", "102 (fixture) S 100 102 102 1 102 " + "0 " * 14)
        (self.proc / "104/stat").unlink()
        write_text_atomic(self.proc / "105/stat", "105 (fixture) S 100 105 100 1 103 " + "0 " * 14)
        write_text_atomic(self.proc / "106/stat", "106 (fixture) S 100 106 100 0 -1 " + "0 " * 14)
        write_text_atomic(self.proc / "108/stat", "108 (fixture) S 100 108 100 0 -1 " + "0 " * 14)
        daemon = codex_daemon.CodexDaemon(self.root / "account", self.root / "socket")
        arguments = herdr._process_arguments  # pyright: ignore[reportPrivateUsage]

        def read_arguments(path: Path) -> list[str]:
            if path.name in ("106", "107"):
                raise PermissionError("fixture argv")
            return arguments(path)

        def native(pid: int, _kind: str) -> herdr.NativeAgentProcess:
            if pid == 108:
                return herdr.NativeAgentProcess(herdr.LaunchArgument("TEST-old-thread"), "1", {})
            raise herdr_types.HerdrFailure("fixture unknown")

        def display(pid: int) -> str:
            return f"TEST-pane-{pid}"

        with (patch.object(codex_daemon, "read_daemons", return_value=[
                  codex_daemon.DaemonRead(daemon, codex_daemon.DaemonUnreadable("fixture"))]),
              patch.object(herdr, "_process_arguments", side_effect=read_arguments),
              patch.object(herdr, "native_process", side_effect=native),
              patch.object(herdr, "_process_display_name", side_effect=display),
              patch.object(herdr.Herdr, "result", side_effect=AssertionError("no server call"))):
            observed = herdr.codex_conversations()
        self.assertCountEqual(observed.unknown, [
            "TEST-pane-103 (Codex thread unknown)", "TEST-pane-104 (Codex thread unknown)",
            "TEST-pane-107 (process argv unknown)",
            f"{daemon.home} (Codex daemon unknown: fixture)"])

    def test_darwin_unknown_codex_requires_a_foreground_group_and_keeps_failed_reads(self) -> None:
        processes = [herdr._UserProcess(pid, 1, "codex", herdr.UnreadableProcessArguments("fixture"))  # pyright: ignore[reportPrivateUsage]
                     for pid in (101, 102, 103)]

        def read(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            self.assertEqual(argv[1:4], ["-o", "pgid=,tpgid=", "-p"])
            self.assertGreater(timeout, 0)
            if argv[-1] == "103":
                raise OSError("fixture stat")
            return subprocess.CompletedProcess(argv, 0, "101 -1" if argv[-1] == "101" else "102 102", "")

        with (patch.object(herdr, "_PLATFORM", "darwin"),
              patch.object(herdr, "_darwin_processes", return_value=processes),
              patch.object(herdr, "run_program", side_effect=read),
              patch.object(codex_daemon, "read_daemons", return_value=[]),
              patch.object(herdr, "_process_display_name", side_effect=str)):
            observed = herdr.codex_conversations()
        self.assertEqual(observed.unknown, ("102 (Codex argv unknown)", "103 (Codex argv unknown)"))

    def record_is_live(self, record: SessionRecord) -> bool:
        return (self.proc / str(record["pid"]) / "alive").exists()

    def registered_name(self, session_id: str) -> str:
        for path in self.records.glob("*.json"):
            record = read_session(path)
            if not isinstance(record, UnreadableSessionRecord) and record["sessionId"] == session_id:
                return record["name"]
        raise ValueError(f"no fake session {session_id}")

    def respond(self, names: list[str], *, tabs: tuple[str | None, ...] = (), error: str = "", native_names: bool = True) -> None:
        """Running sessions `names`; the shared session `agents` holds one tab per label in `tabs`, pane w1:p1 first."""
        entries = [herdr.SessionEntry(name=name, running=True, default=name == "default",
                                     session_dir=str(self.root / name), socket_path="fake-socket")
                   for name in names]
        reply = SessionListReply(ok=True, result=herdr.SessionListResult(sessions=entries))
        response: CommandResponse = {"stdout": json.dumps(reply),
                                     "code": 0}
        if error:
            refusal = herdr.HerdrRefusal(error=herdr.HerdrError(code="unreadable", message=error))
            response = {"stdout": json.dumps(refusal),
                        "code": 1}
        panes = [{"pane_id": f"w1:p{index}", "label": label, "workspace_id": "w1", "tab_id": f"w1:t{index}"}
                 for index, label in enumerate(tabs, 1)]
        if native_names:
            launches: dict[str, pane_launch.PaneLaunch] = {}
            for pane in panes:
                if isinstance(label := pane["label"], str):
                    entry = pane_launch.launch(str(pane["pane_id"]), fixture_runtime_id("open-" + label),
                        str(self.root), {}, ["claude", "-n", label], kind="claude")
                    launches[str(pane["pane_id"])] = entry
            pane_launch.save(pane_launch.record_directory() / "agents.json", launches, record=staff.StaffSnapshot(()))
        _ = self.responses.write_text(json.dumps({
            "--session default session list --json": response,
            **{f"--session {name} pane list": {"stdout": json.dumps({"result": {"panes": panes}}), "code": 0}
               for name in names},
            **{f"--session {name} pane process-info --pane {pane['pane_id']}": pane_process_reply()
               for name in names for pane in panes},
        }))

    def observe(self, pane: str, info: dict[str, object], *, session: str = "agents") -> None:
        replies = cast(dict[str, CommandResponse], json.loads(self.responses.read_text()))
        replies[f"--session {session} pane process-info --pane {pane}"] = {
            "code": 0, "stdout": json.dumps({"result": {"process_info": info}})}
        _ = self.responses.write_text(json.dumps(replies))

    def observe_agent(self, pane: str, pid: int, *arguments: str) -> None:
        self.observe(pane, {"foreground_processes": [{"pid": pid, "argv": list(arguments)}]})

    def process(self, pid: int, parent: int, argv: list[str], environment: dict[str, str]) -> None:
        directory = self.proc / str(pid)
        directory.mkdir()
        _ = (directory / "stat").write_text(f"{pid} (fake process) S {parent} " + "0 " * 20)
        _ = (directory / "status").write_text(f"Name:\tfake\nPPid:\t{parent}\nUid:\t{os.getuid()}\n")
        _ = (directory / "cmdline").write_bytes(("\0".join(argv) + "\0").encode())
        _ = (directory / "environ").write_bytes(
            ("\0".join(f"{key}={value}" for key, value in environment.items()) + "\0").encode())
        (directory / "cwd").symlink_to(self.root, target_is_directory=True)

    def server(self, pid: int, name: str) -> None:
        self.process(pid, 1, ["herdr", "--session", name, "server"], {})
        config = self.root / "config"
        os.environ["XDG_CONFIG_HOME"] = str(config)
        table = self.proc / "net/unix"
        table.parent.mkdir(exist_ok=True)
        with table.open("a") as output:
            _ = output.write(f"0: 2 0 00010000 0001 01 {pid} {config}/herdr/sessions/{name}/herdr.sock\n")
        fd = self.proc / str(pid) / "fd"
        fd.mkdir()
        (fd / "3").symlink_to(f"socket:[{pid}]")

    def claude(self, pid: int, server: int, name: str, *, pane: str, updated: int = 1, live: bool = True,
               marks: dict[str, str] | None = None) -> None:
        self.process(pid, server, ["/bin/claude"], {"HERDR_PANE_ID": pane, **(marks or {})})
        if live:
            (self.proc / str(pid) / "alive").touch()
        identity = (marks or {}).get("CLAUDE_CODE_SESSION_ID", fixture_runtime_id(f"pane-session-{pid}"))
        record = SessionRecord(pid=pid, sessionId=identity, name=name, messagingSocketPath="fake-socket",
                               updatedAt=updated, procStart="0", tmux="", formerNames=[])
        _ = (self.records / f"{pid}.json").write_text(json.dumps(record))

    def register_showrunner(self, pid: int) -> None:
        doc = self.root / "production.md"
        _ = doc.write_text("fake production")
        record = read_session(self.records / f"{pid}.json")
        assert not isinstance(record, UnreadableSessionRecord)
        identity = record["sessionId"] if staff.snapshot().by_current_session(record["sessionId"]) is None else ""
        owner = fixture_member("showrunner", name="fixture", doc=staff.LiveDoc("natedev", doc), runtime_id=identity)
        instance = self.state / f"showrunner-{owner.id}"
        instance.mkdir()
        _ = (instance / "conf").write_text(
            f"TARGET=session:{owner.id}\nCHECK=/fake/production_check.sh {owner.id}\n")

    def call(self, *arguments: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = herdr_sessions.main(["herdr_sessions.py", *arguments])
        return code, stdout.getvalue(), stderr.getvalue()

    def commands(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [cast(list[str], json.loads(line)) for line in self.log.read_text().splitlines()]

    def test_list_prints_claude_name_after_the_pane_id_changes_on_move(self) -> None:
        self.respond(["agents"], tabs=("fix-rounds",))
        self.server(100, "agents")
        self.process(11, 100, ["zsh"], {"HERDR_PANE_ID": "wM:pM"})
        member = unit_membership("sdlc", "fix-rounds")
        self.claude(12, 11, "fix-rounds", pane="wM:pM", marks={"CLAUDE_CODE_SESSION_ID": member.current_session})
        replies = cast(dict[str, CommandResponse], json.loads(self.responses.read_text()))
        replies["--session agents pane list"] = {"code": 0, "stdout": json.dumps({"result": {"panes": [
            {"pane_id": "wM:pR", "workspace_id": "wM", "label": "fix-rounds"}]}})}
        replies["--session agents pane process-info --pane wM:pR"] = {
            "code": 0, "stdout": json.dumps({"result": {"process_info": {
                "shell_pid": 11, "foreground_processes": [{"pid": 12, "argv": ["claude"]}]}}})}
        replies["--session agents workspace list"] = {"code": 0, "stdout": json.dumps({"result": {
            "workspaces": [{"workspace_id": "wM", "label": "sdlc"}]}})}
        _ = self.responses.write_text(json.dumps(replies))
        self.assertEqual(self.call("list"), (0, "fix-rounds\tunit sdlc/fix-rounds\tfix-rounds\n", ""))

    def test_list_reads_each_pane_once_without_a_process_placement_scan(self) -> None:
        self.respond(["agents"], tabs=("one", "two"))
        self.server(100, "agents")
        self.claude(101, 100, "first", pane="w1:p1")
        self.claude(102, 100, "newest", pane="w1:p1", updated=2)
        self.claude(103, 100, "second", pane="w1:p2")
        self.observe_agent("w1:p1", 101, "claude")
        self.observe_agent("w1:p2", 103, "claude")
        with (patch.object(herdr, "herdr_places", side_effect=AssertionError("list uses pane ownership")),
              patch.object(herdr, "herdr_place_of", side_effect=AssertionError("list uses pane ownership"))):
            self.assertEqual(self.call("list"), (0, "one\tstandalone\tfirst\ntwo\tstandalone\tsecond\n", ""))
        self.assertEqual([command for command in self.commands() if "process-info" in command], [
            ["--session", "agents", "pane", "process-info", "--pane", pane] for pane in ("w1:p1", "w1:p2")])

    def test_list_prints_each_tab_of_the_shared_session_with_its_proved_role_and_claude_name(self) -> None:
        self.respond(["agents", "other"], tabs=("unit", "showrunner", "standalone", None))
        self.server(100, "agents")
        self.server(900, "other")
        parent = showrunner_relationship("build-followups")
        unit = fixture_member("unit", name="herdr-trial", parent=parent.id)
        marks = {('' + 'SHOWRUNNER_' + 'UNIT'): "build-followups", ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "herdr-trial", "CLAUDE_CODE_SESSION_ID": unit.id}
        self.claude(101, 100, "old-unit-name", pane="w1:p1", marks=marks)
        self.claude(102, 100, "new-unit-name", pane="w1:p1", updated=2, marks=marks)
        self.claude(103, 100, "dead-newest", pane="w1:p1", updated=3, live=False)
        self.claude(201, 100, "director", pane="w1:p2")
        self.register_showrunner(201)
        self.claude(301, 100, "solo", pane="w1:p3")
        self.claude(401, 1, "outside-herdr", pane="w1:p3", updated=9)
        # Another session's pane ids never name a tab of the shared session.
        self.claude(901, 900, "elsewhere", pane="w1:p4", updated=9, marks=marks)
        _ = (self.records / "malformed.json").write_text("{broken")
        for pane, pid in (("w1:p1", 101), ("w1:p2", 201), ("w1:p3", 301)):
            self.observe_agent(pane, pid, "claude")
        code, stdout, stderr = self.call("list")
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(stdout, "unit\tunit build-followups/herdr-trial\told-unit-name\n"
                         + "showrunner\tshowrunner\tdirector\nstandalone\tstandalone\tsolo\n"
                         + "w1:p4\tstandalone\t\n")
        self.assertEqual(self.commands(), [["--session", "default", "session", "list", "--json"],
                                           ["--session", "agents", "pane", "list"],
                                           *[["--session", "agents", "pane", "process-info", "--pane", f"w1:p{index}"]
                                             for index in range(1, 5)]])

        owner = staff.snapshot().by_current_session(fixture_runtime_id("pane-session-201"))
        assert owner is not None
        _ = staff.rename(owner.id, "renamed-showrunner")
        self.assertIn("showrunner\tshowrunner\tdirector\n", self.call("list")[1])

    def test_partial_discovery_does_not_mislabel_an_unknown_showrunner_standalone(self) -> None:
        self.respond(["agents"], tabs=("unknown",))
        self.server(100, "agents")
        self.claude(101, 100, "director", pane="w1:p1")
        partial = showrunners.ShowrunnerDiscovery([], (
            showrunners.ShowrunnerLookupFailure("director", "fixture lookup failed"),))
        with patch.object(herdr_sessions, "registered_showrunners", return_value=partial):
            code, output, errors = self.call("list")
        self.assertEqual((code, output), (3, ""))
        self.assertIn("fixture lookup failed", errors)

    def test_list_uses_the_proved_owner_for_unit_and_showrunner_roles(self) -> None:
        self.respond(["agents"], tabs=("unit", "solo", "runner"))
        self.server(100, "agents")
        unit = unit_membership("build", "codex-unit")
        child = unit_membership("build", "claude-unit")
        self.process(456, 100, ["codex"], {"HERDR_PANE_ID": "w1:p1"})
        self.claude(457, 456, "child", pane="w1:p1", marks={"CLAUDE_CODE_SESSION_ID": child.id})
        self.process(556, 100, ["codex"], {"HERDR_PANE_ID": "w1:p2"})
        self.claude(557, 556, "child-runner", pane="w1:p2")
        self.register_showrunner(557)
        self.claude(558, 100, "runner", pane="w1:p3", marks={"CLAUDE_CODE_SESSION_ID":
            fixture_runtime_id("pane-session-557")})

        def read_native(pid: int, kind: str, _report: str = "") -> herdr.NativeAgentProcess:
            identity = {456: unit.current_session, 457: child.current_session,
                        556: fixture_runtime_id("solo-codex"), 557: fixture_runtime_id("pane-session-557"),
                        558: fixture_runtime_id("pane-session-557")}[pid]
            return herdr.NativeAgentProcess(
                herdr.PaneSessionReport(identity) if kind == "codex" else herdr.EnvironmentThread(identity),
                "0", {})

        with (codex_foreground_cases(self.root) as cases,
              patch.object(herdr, "native_process", side_effect=read_native)):
            for case in cases:
                with self.subTest(case=case.name):
                    foreground = herdr.json_items(case.info["foreground_processes"], "fixture processes")
                    moved: list[dict[str, object]] = []
                    for value in foreground:
                        process = herdr.json_object(value, "fixture process")
                        moved.append({**process, "pid": cast(int, process["pid"]) + 100})
                    self.observe("w1:p1", case.info)
                    self.observe("w1:p2", {**case.info, "foreground_processes": moved})
                    self.observe("w1:p3", {"foreground_processes": [{"pid": 558, "argv": ["claude"]}]})
                    rows = ("unit\tunit build/codex-unit\t\nsolo\tstandalone\t\n" if case.owner_proved
                            else "unit\tunknown\t\nsolo\tunknown\t\n")
                    self.assertEqual(self.call("list"), (0, rows + "runner\tshowrunner\trunner\n", ""))

    def test_list_reports_an_unreadable_node_wrapper_as_unknown(self) -> None:
        self.respond(["agents"], tabs=("wrapped",))
        replies = cast(dict[str, CommandResponse], json.loads(self.responses.read_text()))
        replies["--session agents pane list"] = {"code": 0, "stdout": json.dumps({"result": {"panes": [
            {"pane_id": "w1:p1", "label": "wrapped", "session_id": fixture_runtime_id("node-wrapper")}
        ]}})}
        _ = self.responses.write_text(json.dumps(replies))
        for program in ("node", "nodejs"):
            with self.subTest(program=program):
                self.observe("w1:p1", {"foreground_processes": [{"pid": 456, "name": program, "argv": []}]})
                self.assertEqual(self.call("list"), (0, "wrapped\tunknown\t\n", ""))

    def test_unit_role_takes_precedence_over_showrunner(self) -> None:
        self.respond(["agents"], tabs=("unit",))
        self.server(100, "agents")
        unit = unit_membership("build", "one")
        self.claude(101, 100, "director", pane="w1:p1", marks={('' + 'SHOWRUNNER_' + 'UNIT'): "build", ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "one",
                                                              "CLAUDE_CODE_SESSION_ID": unit.id})
        self.register_showrunner(101)
        self.observe_agent("w1:p1", 101, "claude")
        self.assertEqual(self.call("list"), (0, "unit\tunit build/one\tdirector\n", ""))

    def test_staff_marks_are_visible_without_a_claude_record(self) -> None:
        self.respond(["agents"], tabs=("unit",))
        self.server(100, "agents")
        unit = unit_membership("build", "one")
        self.process(101, 100, ["codex", "resume", unit.id], {"HERDR_PANE_ID": "w1:p1", ('' + 'SHOWRUNNER_' + 'UNIT'): "build",
                                                ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "one", "CODEX_THREAD_ID": unit.id})
        (self.proc / "101" / "fd").mkdir()
        rollout = self.root / ("rollout-" + str(unit.current_session) + ".jsonl")
        _ = rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": unit.current_session}}) + "\n")
        (self.proc / "101/fd/4").symlink_to(rollout)
        self.observe_agent("w1:p1", 101, "codex", "resume", unit.id)
        with patch.object(runtime_sessions, "process_start", return_value="fixture-codex-start"):
            self.assertEqual(self.call("list"), (0, "unit\tunit build/one\t\n", ""))

    def test_an_inherited_codex_thread_id_does_not_make_a_shell_a_unit_owner(self) -> None:
        self.respond(["agents"], tabs=("terminal",))
        self.server(100, "agents")
        unit = unit_membership("build", "one")
        self.process(101, 100, ["zsh"], {"HERDR_PANE_ID": "w1:p1", ('' + 'SHOWRUNNER_' + 'UNIT'): "build",
                                       ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "one", "CODEX_THREAD_ID": unit.id})
        self.assertEqual(self.call("list"), (0, "terminal\tstandalone\t\n", ""))

    def test_list_classifies_unmarked_units_and_transferred_identity_from_one_staff_read(self) -> None:
        self.respond(["agents"], tabs=("herdr", "shutdown", "style", "former-name", "terminal"))
        self.server(100, "agents")
        for name in ("herdr", "shutdown", "style"):
            _ = unit_membership("sdlc", name)
        pinned = unit_membership("sdlc", "models")
        for pid, pane, name in ((101, "w1:p1", "herdr"), (102, "w1:p2", "shutdown"), (103, "w1:p3", "style")):
            member = unit_membership("sdlc", name)
            self.claude(pid, 100, name, pane=pane, marks={"CLAUDE_CODE_SESSION_ID": member.id})
        self.claude(104, 100, "models", pane="w1:p4", marks={
            "CLAUDE_CODE_SESSION_ID": pinned.id, ('' + 'SHOWRUNNER_' + 'UNIT'): "natedev", ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "old"})
        self.process(105, 100, ["sleep", "600"], {"HERDR_PANE_ID": "w1:p5", ('' + 'SHOWRUNNER_' + 'UNIT'): "sdlc",
                                                ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "missing"})
        replies = cast(dict[str, CommandResponse], json.loads(self.responses.read_text()))
        panes = [{"pane_id": f"w1:p{index}", "label": name, "workspace_id": "w1"}
                 for index, name in enumerate(("herdr", "shutdown", "style", "former-name", "terminal"), 1)]
        panes.append({"pane_id": "w2:p1", "label": "style", "workspace_id": "w2"})
        panes.append({"pane_id": "w1:unowned", "label": "style", "workspace_id": "w1"})
        replies["--session agents pane list"] = {"stdout": json.dumps({"result": {"panes": panes}}), "code": 0}
        replies["--session agents workspace list"] = {"stdout": json.dumps({"result": {"workspaces": [
            {"workspace_id": "w1", "label": "sdlc"}, {"workspace_id": "w2", "label": "natedev"}]}}), "code": 0}
        _ = self.responses.write_text(json.dumps(replies))
        for index in range(1, 5):
            self.observe_agent(f"w1:p{index}", 100 + index, "claude")
        self.observe_agent("w1:p5", 105, "sleep")
        for pane in ("w2:p1", "w1:unowned"):
            self.observe(pane, {"foreground_processes": []})

        with patch.object(staff, "snapshot", wraps=staff.snapshot) as read:
            self.assertEqual(self.call("list"), (0,
                "herdr\tunit sdlc/herdr\therdr\nshutdown\tunit sdlc/shutdown\tshutdown\n"
                + "style\tunit sdlc/style\tstyle\nformer-name\tunit sdlc/models\tmodels\n"
                + "terminal\tstandalone\t\nstyle\tstandalone\t\nstyle\tstandalone\t\n", ""))
        read.assert_called_once_with()

    def test_partial_staff_marks_do_not_make_a_unit_role(self) -> None:
        self.respond(["agents"], tabs=("solo",))
        self.server(100, "agents")
        self.claude(101, 100, "solo-name", pane="w1:p1", marks={('' + 'SHOWRUNNER_' + 'UNIT'): "build"})
        self.observe_agent("w1:p1", 101, "claude")
        self.assertEqual(self.call("list"), (0, "solo\tstandalone\tsolo-name\n", ""))

    def test_sort_tabs_ignores_saved_order_saves_unit_groups_and_orders_split_tabs(self) -> None:
        from scripts.herdr.test_herdr import LayoutHerdr
        members = {name: unit_membership("boss", name) for name in ("mike", "zulu")}
        members.update({name: fixture_member("showrunner", name=name) for name in ("boss", "split")})
        for name, parent in (("apple", "boss"), ("zebra", "split"), ("alpha", "split")):
            members[name] = fixture_member("worker", name=name, parent=members[parent].id)
        self.respond(["agents"])
        self.server(100, "agents")
        client = LayoutHerdr("agents")
        client.spaces = [("w1", "boss"), ("w2", "split")]
        for space, titles in (("w1", ("boss", "zulu", "apple", "mike")), ("w2", ("split", "zebra", "alpha"))):
            for title in titles:
                _ = client.add_tab(space, title)
        client.tabs.insert(5, {**client.tabs[4], "pane_id": "split-sibling"})
        before = {pane["pane_id"]: pane["tab_id"] for pane in client.tabs}
        for pid, pane in enumerate(client.tabs, 101):
            self.claude(pid, 100, pane["label"], pane=pane["pane_id"],
                        marks={"CLAUDE_CODE_SESSION_ID": pane["session_id"]})
        path = herdr.layout_path("agents")
        path.parent.mkdir(parents=True)
        _ = path.write_text(json.dumps(herdr.SavedLayout(at=100.0, workspaces=[herdr.SavedSpace(
            name="boss", seen=100.0, tabs=[herdr.SavedMemberTab(staff_id=members[pane["label"]].id, seen=100.0)
                                         for pane in client.tabs[:4]])])))
        running = herdr.live_sessions()
        with (fake_unit_host.private_process_registry(), patch.object(herdr, "Herdr", return_value=client),
              patch.object(herdr, "live_sessions", return_value=running)):
            self.assertEqual(self.call("sort-tabs"), (0, "", ""))
        self.assertEqual(client.commands, [("tab.move", before["p8"], "1"), ("tab.move", before["p14"], "1")])
        self.assertEqual({pane["pane_id"]: pane["tab_id"] for pane in client.tabs}, before)
        saved = {space["name"]: [tab["staff_id"] for tab in space["tabs"]] for space in herdr.saved_layout("agents")["workspaces"]}
        self.assertEqual(saved, {space: [members[title].id for title in titles] for space, titles in
                                 {"boss": ["boss", "mike", "zulu", "apple"], "split": ["split", "alpha", "zebra"]}.items()})

    def test_list_follows_the_named_shared_session(self) -> None:
        shared = self.root / "config/herdr/shared-session"
        shared.parent.mkdir(parents=True)
        _ = shared.write_text("desk\n")
        self.respond(["agents", "desk"], tabs=("not-shown",))
        replies = cast(dict[str, CommandResponse], json.loads(self.responses.read_text()))
        replies["--session desk pane list"] = {"stdout": json.dumps({"result": {"panes": [
            {"pane_id": "w2:p1", "label": "writing"}]}}), "code": 0}
        _ = self.responses.write_text(json.dumps(replies))
        self.observe("w2:p1", {"foreground_processes": []}, session="desk")
        self.assertEqual(self.call("list"), (0, "writing\tstandalone\t\n", ""))

    def test_empty_list(self) -> None:
        self.assertEqual(self.call("list"), (0, "", ""))
        self.assertEqual(self.commands(), [["--session", "default", "session", "list", "--json"]])

    def test_remote_list_runs_the_hosts_cli_and_preserves_its_output(self) -> None:
        output = "writing\tstandalone\tmy conversation\nunit\tunit production/unit\tdirector\n"
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                ["ssh"], 0, output, "")) as remote:
            self.assertEqual(self.call("list", "--on", "user@mac"), (0, output, ""))
        remote.assert_called_once_with(
            ["ssh", "user@mac", "~/.claude/scripts/lib/py", "~/.claude/scripts/herdr/herdr_sessions.py", "list"],
            capture_output=True, text=True, check=False, timeout=15,
        )
        self.assertEqual(self.commands(), [])

    def test_remote_list_failures_name_the_host_and_return_one_line(self) -> None:
        for status, reason in ((255, "ssh: host unreachable\nConnection closed\n"),
                               (1, "herdr_sessions: cannot read sessions\n"), (3, "")):
            with (self.subTest(status=status), patch.object(subprocess, "run", return_value=
                    subprocess.CompletedProcess(["ssh"], status, "partial output", reason))):
                code, output, error = self.call("list", "--on", "mac")
            self.assertEqual((code, output), (1, ""))
            self.assertEqual(len(error.splitlines()), 1)
            self.assertIn(f"mac: remote list failed (ssh exit {status})", error)
            self.assertIn(" ".join(reason.split()) or "no error message", error)
        self.assertEqual(self.commands(), [])

    def test_remote_list_timeout_and_missing_ssh_return_one_without_a_traceback(self) -> None:
        for failure, reason in ((subprocess.TimeoutExpired(["ssh"], 15), "timed out after 15 seconds"),
                                (FileNotFoundError("ssh not installed"), "ssh not installed")):
            with self.subTest(reason=reason), patch.object(subprocess, "run", side_effect=failure):
                code, output, error = self.call("list", "--on", "mac")
            self.assertEqual((code, output), (1, ""))
            self.assertEqual(len(error.splitlines()), 1)
            self.assertIn("mac: remote list", error)
            self.assertIn(reason, error)
            self.assertNotIn("Traceback", error)
        self.assertEqual(self.commands(), [])

    def test_remote_attach_restores_under_lock_then_runs_the_local_client(self) -> None:
        binary = os.environ["HERDR_BIN"]
        fixture_run = subprocess.run
        lock = self.root / "config/herdr/sessions/agents/reboot.lock"
        name = "writing tools"

        def submit(client: herdr.Herdr) -> subprocess.CompletedProcess[str]:
            with lock.open("r") as held, self.assertRaises(BlockingIOError):
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.respond(["agents"], tabs=(name,))
            replies = cast(dict[str, CommandResponse], json.loads(self.responses.read_text()))
            replies["--session agents status server"] = {"stdout": "status: running\n", "code": 0}
            write_text_atomic(self.responses, json.dumps(replies))
            return subprocess.CompletedProcess(client.argv("server"), 0, "", "")

        def run(command: list[str], *, capture_output: bool, text: bool, check: bool, timeout: float,
                env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            if command[0] == binary:
                return fixture_run(command, capture_output=capture_output, text=True, check=check, timeout=timeout, env=env)
            self.assertTrue(text)
            self.assertGreater(timeout, herdr_sessions.SERVER_RESTORE_TIMEOUT_MS / 1000)
            self.assertEqual(command, ["ssh", "user@mac", "~/.claude/scripts/lib/py",
                "~/.claude/scripts/herdr/herdr_sessions.py", "focus", "'writing tools'"])
            code, output, errors = self.call("focus", name)
            return subprocess.CompletedProcess(command, code, output, errors)

        def attach(_binary: str, _arguments: list[str]) -> None:
            self.assertEqual(self.commands()[-3:], self.focused("w1:t1"))
            raise SystemExit(0)

        with (patch.object(subprocess, "run", side_effect=run),
              patch.object(herdr, "_submit_server", side_effect=submit) as server,
              patch.object(herdr, "_server_unit_active", return_value=True),
              patch.object(os, "execvp", side_effect=attach) as execute):
            with self.assertRaises(SystemExit) as replaced:
                _ = self.call("attach-remote", "user@mac", name)
        self.assertEqual(replaced.exception.code, 0)
        server.assert_called_once()
        execute.assert_called_once_with(binary, [
            binary, "--remote", "user@mac", "--session", "agents", "--remote-keybindings", "local"])

    def test_remote_attach_stops_when_the_remote_reboot_lock_refuses_focus(self) -> None:
        diagnostic = "A reboot is running; wait for it to end.\n"
        with (patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(["ssh"], 1, "", diagnostic)),
              patch.object(os, "execvp") as execute):
            self.assertEqual(self.call("attach-remote", "mac", "writing"),
                             (1, "", f"herdr_sessions: mac: {diagnostic}"))
        execute.assert_not_called()
        self.assertEqual(self.commands(), [])

    def test_remote_attach_exec_failure_names_its_host(self) -> None:
        with (patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(["ssh"], 0, "agents\n", "")),
              patch.object(os, "execvp", side_effect=OSError("attach failed"))):
            self.assertEqual(self.call("attach-remote", "mac", "writing"),
                             (1, "", "herdr_sessions: mac: attach failed: attach failed\n"))
        self.assertEqual(self.commands(), [])

    def test_help_explains_remote_list_and_attach(self) -> None:
        code, output, error = self.call("--help")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("list --on <host>: list herdr sessions on that host over SSH", output)
        self.assertIn("attach-remote <host> <name>: attach to that host's herdr session", output)
        self.assertEqual(self.commands(), [])

    def test_session_without_a_registry_has_an_empty_claude_name(self) -> None:
        self.respond(["agents"], tabs=("empty",))
        self.records.rmdir()
        self.assertEqual(self.call("list"), (0, "empty\tstandalone\t\n", ""))

    def focused(self, tab: str) -> list[list[str]]:
        """The commands that find tab `tab` of the shared session and show it."""
        return [["--session", "agents", "pane", "list"], ["--session", "agents", "workspace", "focus", "w1"],
                ["--session", "agents", "tab", "focus", tab]]

    def test_attach_focuses_the_named_tab_then_attaches_the_shared_session(self) -> None:
        self.respond(["agents"], tabs=("other", "target"))
        with patch.object(os, "execvp", side_effect=SystemExit(0)) as execute:
            with self.assertRaises(SystemExit) as replaced:
                _ = self.call("attach", "target")
        self.assertEqual(replaced.exception.code, 0)
        binary = os.environ["HERDR_BIN"]
        execute.assert_called_once_with(binary, [binary, "--session", "agents", "client"])
        self.assertEqual(self.commands(), [["--session", "default", "session", "list", "--json"],
                                           ["--session", "agents", "pane", "list"],
                                           ["--session", "agents", "pane", "list"],
                                           ["--session", "agents", "pane", "process-info", "--pane", "w1:p1"],
                                           ["--session", "agents", "pane", "process-info", "--pane", "w1:p2"],
                                           *self.focused("w1:t2")])

    def test_attach_cannot_restore_a_server_during_reboot(self) -> None:
        lock = herdr.reboot_lock_path()
        lock.parent.mkdir(parents=True, exist_ok=True)
        with (lock.open("a") as held, patch.object(herdr, "live_sessions", return_value=[]),
              patch.object(herdr, "run_program") as command, patch.object(os, "execvp") as execute):
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.call("attach", "target"),
                             (1, "", "A reboot is running; wait for it to end.\n"))
        command.assert_not_called()
        execute.assert_not_called()

    def test_focus_shows_the_named_tab_and_prints_the_shared_session(self) -> None:
        for shown in (None, "old-member-title"):
            with self.subTest(member_title=shown):
                case = HerdrSessionsTests()
                case.setUp()
                try:
                    case.respond(["agents"], tabs=("target", shown), native_names=False)
                    member = fixture_member("showrunner", name="target")
                    case.server(99, "agents")
                    case.process(111, 99, ["zsh"], {})
                    case.claude(112, 111, "target", pane="w1:p2",
                                marks={"CLAUDE_CODE_SESSION_ID": str(member.current_session), "HERDR_SESSION": "agents"})
                    responses = cast(dict[str, CommandResponse], json.loads(case.responses.read_text()))
                    responses["--session agents pane process-info --pane w1:p2"] = {
                        "code": 0, "stdout": json.dumps({"result": {"process_info": {
                            "shell_pid": 111, "foreground_process_group_id": 112,
                            "foreground_processes": [{"pid": 112, "argv": ["claude"]}]}}})}
                    _ = case.responses.write_text(json.dumps(responses))
                    with fake_unit_host.private_process_registry():
                        self.assertEqual(case.call("focus", "target"), (0, "agents\n", ""))
                    self.assertEqual(case.commands()[-3:], case.focused("w1:t2"))
                finally:
                    case.doCleanups()

        self.respond(["agents"], tabs=("target",))
        with patch.object(os, "execvp") as execute:
            self.assertEqual(self.call("focus", "target"), (0, "agents\n", ""))
        execute.assert_not_called()
        self.assertEqual(self.commands()[-3:], self.focused("w1:t1"))

    def test_attach_finds_a_moved_codex_pane_without_a_server_session(self) -> None:
        self.respond(["agents"], tabs=("old", "moved"), native_names=False)
        native = fixture_runtime_id("moved-codex")
        entry = pane_launch.launch("w9:p9", native, str(self.root), {}, ["codex", "-n", "target"], kind="codex")
        pane_launch.save(pane_launch.record_directory() / "agents.json", {"w9:p9": entry}, record=staff.StaffSnapshot(()))
        self.server(99, "agents")
        self.process(111, 99, ["zsh"], {})
        self.process(112, 111, ["codex", "resume", native], {"HERDR_SESSION": "agents", "HERDR_PANE_ID": "w1:p2", "CODEX_THREAD_ID": native})
        responses = cast(dict[str, CommandResponse], json.loads(self.responses.read_text()))
        responses["--session agents pane process-info --pane w1:p2"] = {"code": 0, "stdout": json.dumps({"result": {"process_info": {
            "shell_pid": 111, "foreground_process_group_id": 112,
            "foreground_processes": [{"pid": 112, "argv": ["codex", "resume", native]}]}}})}
        _ = self.responses.write_text(json.dumps(responses))
        with fake_unit_host.private_process_registry():
            self.assertEqual(self.call("focus", "target"), (0, "agents\n", ""))
        self.assertEqual(self.commands()[-3:], self.focused("w1:t2"))

    def test_attach_finds_bare_binary_on_path(self) -> None:
        self.respond(["agents"], tabs=("target",))
        fake = self.root / "herdr"
        source = Path(__file__).with_name("fake_herdr.py").read_text()
        _ = fake.write_text("#!" + sys.executable + "\n" + source.split("\n", 1)[1])
        fake.chmod(0o755)
        with patch.dict(os.environ, {"HERDR_BIN": "herdr", "PATH": str(self.root)}):
            result = subprocess.run(
                [sys.executable, str(Path(herdr_sessions.__file__)), "attach", "target"],
                capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
            )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual(self.commands(), [
            ["--session", "default", "session", "list", "--json"],
            ["--session", "agents", "pane", "list"], ["--session", "agents", "pane", "list"],
            ["--session", "agents", "pane", "process-info", "--pane", "w1:p1"],
            *self.focused("w1:t1"),
            ["--session", "agents", "client"],
        ])

    def test_herdr_failure_returns_unreadable_status(self) -> None:
        self.respond([], error="cannot read sessions")
        for arguments in (("list",), ("attach", "missing")):
            with self.subTest(arguments=arguments):
                code, stdout, stderr = self.call(*arguments)
                self.assertEqual((code, stdout), (3, ""))
                self.assertIn("cannot read sessions", stderr)

    def test_missing_herdr_returns_unreadable_status(self) -> None:
        with patch.dict(os.environ, {"HERDR_BIN": str(self.root / "missing")}):
            code, stdout, stderr = self.call("list")
        self.assertEqual((code, stdout), (3, ""))
        self.assertIn("herdr_sessions:", stderr)

    def test_list_timeout_returns_unreadable_status_without_traceback(self) -> None:
        with patch.object(herdr, "run_program", side_effect=subprocess.TimeoutExpired("fake-herdr", 0.01)):
            code, stdout, stderr = self.call("list")
        self.assertEqual((code, stdout), (3, ""))
        self.assertIn("herdr_sessions:", stderr)
        self.assertNotIn("Traceback", stderr)

    def test_attach_exec_failure_returns_unreadable_status(self) -> None:
        self.respond(["agents"], tabs=("target",))
        with patch.object(os, "execvp", side_effect=OSError("attach failed")):
            self.assertEqual(self.call("attach", "target"), (3, "", "herdr_sessions: attach failed\n"))

    def test_ctrl_c_during_list_and_attach_returns_130_with_one_line(self) -> None:
        self.respond(["agents"], tabs=("target",))
        for owner, operation, arguments in (
                (herdr, "live_sessions", ("list",)),
                (herdr.Herdr, "panes", ("list",)),
                (herdr, "foreground_pane_conversation", ("list",)),
                (herdr_sessions, "registered_showrunners", ("list",)),
                (os, "execvp", ("attach", "target"))):
            with self.subTest(operation=operation), patch.object(owner, operation, side_effect=KeyboardInterrupt):
                self.assertEqual(self.call(*arguments), (130, "", "herdr_sessions: stopped\n"))

    def test_remote_commands_reject_option_targets_without_executing_them(self) -> None:
        with patch.object(subprocess, "run") as remote, patch.object(os, "execvp") as execute:
            for target in ("", "-oProxyCommand=anything", "two hosts"):
                for arguments in (("list", "--on", target), ("attach-remote", target, "writing")):
                    with self.subTest(arguments=arguments):
                        code, output, error = self.call(*arguments)
                        self.assertEqual((code, output), (2, ""))
                        self.assertIn("remote host must be an SSH target", error)
        remote.assert_not_called()
        execute.assert_not_called()


    def test_usage_errors_do_not_call_herdr(self) -> None:
        for arguments in ((), ("unknown",), ("list", "extra"), ("attach",), ("attach", ""),
                          ("sort-tabs", "extra"),
                          ("attach", "one", "extra"), ("focus",), ("focus", ""), ("focus", "one", "extra"),
                          ("list", "--on"),
                          ("list", "--on", "mac", "extra"), ("attach-remote", "mac"),
                          ("attach-remote", "mac", ""), ("attach-remote", "mac", "one", "extra")):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.call(*arguments), (2, "", herdr_sessions.USAGE + "\n"))
        self.assertEqual(self.commands(), [])



class StandaloneLaunchTests(unittest.TestCase):
    root: Path = Path()
    proc: Path = Path()
    log: Path = Path()
    responses_path: Path = Path()
    responses: dict[str, CommandResponse | list[CommandResponse]] = {}
    attachments: list[tuple[str, list[str]]] = []
    launches: list[list[str]] = []

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.proc = self.root / "proc"
        self.proc.mkdir()
        self.log = self.root / "commands"
        self.responses_path = self.root / "responses"
        home = self.root / "home"
        home.mkdir()
        write_staff_launch_accounts(home, claude="claude4")
        (home / ".claude/sessions").mkdir(parents=True)
        (self.root / "sessions").mkdir()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(home), "XDG_CONFIG_HOME": str(self.root / "config"), "PATH": os.environ.get("PATH", os.defpath),
            "HERDR_BIN": str(Path(__file__).with_name("fake_herdr.py")),
            "SYSTEMD_RUN": str(Path(__file__).with_name("fake_herdr.py")),
            "SYSTEMCTL": str(Path(__file__).with_name("fake_herdr.py")),
            "HERDR_PROC": str(self.proc), "FAKE_HERDR_LOG": str(self.log),
            "FAKE_HERDR_RESPONSES": str(self.responses_path),
            "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions"),
            "MODELS_CONFIG_FILE": str(write_registry(self.root / "models.conf")),
        }, clear=True))
        _ = self.enterContext(fake_unit_host.private_process_registry())
        self.launches = []
        _ = self.enterContext(patch.object(herdr.Herdr, "run_in_pane", side_effect=self.run_in_pane))
        original_result = herdr.Herdr.result

        def result(client: herdr.Herdr, *arguments: str, **options: float) -> dict[str, object]:
            if arguments[:2] == ("agent", "get") and arguments[2] != "w1:p1":
                raise herdr_types.HerdrFailure("fixture agent is absent", "agent_not_found")
            return original_result(client, *arguments, **options)

        _ = self.enterContext(patch.object(herdr.Herdr, "result", autospec=True, side_effect=result))
        configuration = self.enterContext(scratch_accounts_config())
        templates = Path(__file__).resolve().parents[2] / "config"
        _ = copy_config_file_fixture(templates / "script_prompts.conf", configuration / "script_prompts.conf")
        platform = "darwin" if sys.platform == "darwin" else "linux"
        write_text_atomic(configuration / "machines.conf",
                          (f"aliases=fixture-local\nfixture-local.platform={platform}\n"
                           + f"fixture-local.hosts={remote.local_machine()}\n"))
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {"CLAUDE_CONFIG_DIR": ""}))
        self.responses = {"default": {"stdout": json.dumps({"result": {
            "workspaces": [], "workspace": {"workspace_id": "w1"}, "root_pane": {"pane_id": "w1:p1"}, "tab": {"tab_id": "w1:t1"}, "tabs": [], "panes": [],
        }}), "code": 0}}
        _ = (home / ".claude.json").write_text(json.dumps({"projects": {
            str(self.root): {"hasTrustDialogAccepted": True},
        }, "oauthAccount": {"emailAddress": "legacy@example.invalid"}}))
        self.save()
        self.attachments = []
        _ = self.enterContext(patch.object(os, "execvp", side_effect=self.record_attachment))
        _ = self.numbered_account()

    def save(self) -> None:
        _ = self.responses_path.write_text(json.dumps(self.responses))

    def record_attachment(self, binary: str, argv: list[str]) -> None:
        self.attachments.append((binary, argv))

    def destination(self, environment: dict[str, str] | None = None, *, tabs: tuple[str, ...] = ()) -> None:
        """The shared session `agents` starts with `environment` and holds tabs `tabs`; a new tab opens as pane w1:p1."""
        name = "agents"
        self.responses[f"--session {name} status server"] = [
            {"stdout": "status: stopped", "code": 0}, {"stdout": "status: running", "code": 0},
        ]
        before = [{"pane_id": f"w9:p{index}", "label": label, "workspace_id": "w9", "tab_id": f"w9:t{index}"}
                  for index, label in enumerate(tabs, 1)]
        opened = {"pane_id": "w1:p1", "label": "opened", "workspace_id": "w1", "tab_id": "w1:t1",
                  "terminal_id": "fixture-terminal"}
        self.responses[f"--session {name} pane list"] = [
            {"stdout": json.dumps({"result": {"panes": panes}}), "code": 0} for panes in (before, [*before, opened])]
        for pane in [*before, opened]:
            self.responses[f"--session {name} pane process-info --pane {pane['pane_id']}"] = pane_process_reply()
        entries: dict[str, pane_launch.PaneLaunch] = {str(pane["pane_id"]): pane_launch.launch(str(pane["pane_id"]),
            fixture_runtime_id("standalone-" + str(pane["label"])), str(self.root), {},
            ["claude", "-n", str(pane["label"])], kind="claude") for pane in before}
        pane_launch.save(pane_launch.record_directory() / f"{name}.json", entries, record=staff.StaffSnapshot(()))
        self.responses["--session agents agent get w1:p1"] = CommandResponse(code=0, stdout=json.dumps({
            "result": {"agent": {"terminal_id": "fixture-terminal", "agent": "claude", "agent_status": "idle"}}}))
        self.responses["--session agents pane read w1:p1 --source visible --format ansi"] = CommandResponse(
            code=0, stdout="────────\n❯ \n────────")
        self.save()
        pid = len(list(self.proc.glob("[0-9]*"))) + 100
        process = self.proc / str(pid)
        (process / "fd").mkdir(parents=True)
        (process / "fd/3").symlink_to(f"socket:[{pid}]")
        _ = (process / "environ").write_bytes("\0".join(f"{key}={value}" for key, value in (environment or {}).items()).encode())
        table = self.proc / "net/unix"
        table.parent.mkdir(exist_ok=True)
        with table.open("a") as output:
            _ = output.write(f"0: 2 0 00010000 0001 01 {pid} {self.root}/config/herdr/sessions/{name}/herdr.sock\n")

    def call(self, *arguments: str) -> tuple[int, str]:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = herdr_sessions.main(["herdr_sessions.py", *arguments])
        return code, stderr.getvalue()

    def commands(self) -> list[list[str]]:
        return [cast(list[str], json.loads(line)) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def run_in_pane(self, pane: str, command: list[str], *, terminal: str = "", exit_marker: str = "") -> None:
        if exit_marker:
            self.assertEqual((pane, terminal), ("w1:p1", "fixture-terminal"))
            self.assertEqual(command[:3], [str(Path(herdr.nix_env.__file__).resolve()), "exec-claude", "--prepared"])
            separator = command.index("--")
            self.assertEqual(command[separator + 1], "claude")
            self.launches.append(command[separator + 2:])

    def agent_starts(self) -> list[list[str]]:
        return self.launches

    def tab_opened(self, title: str) -> None:
        """Open one tab in its named workspace within the shared session."""
        workspace, = [command for command in self.commands() if command[2:4] == ["workspace", "create"]]
        self.assertEqual(workspace[:6], ["--session", "agents", "workspace", "create", "--label", title])
        self.assertIn(["--session", "agents", "tab", "rename", "w1:t1", title], self.commands())
        self.assertIn(["--session", "agents", "pane", "rename", "w1:p1", title], self.commands())
        self.assertEqual({command[1] for command in self.commands() if command[0] == "--session"}, {"agents"})

    def numbered_account(self) -> Path:
        notes = self.root / "notes"
        notes.mkdir(exist_ok=True)
        os.environ["AGENT_NOTES_DIR"] = str(notes)
        _ = (notes / "claude4.md").write_text("---\nlogin: numbered@example.invalid\n---\n")
        self.assertEqual(accounts.setup("claude4"), [])
        directory = accounts.account_dir("claude4")
        _ = (directory / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "numbered@example.invalid"},
            "projects": {str(self.root): {"hasTrustDialogAccepted": True}},
        }))
        return directory


    def test_start_and_resume_refuse_before_herdr_when_reboot_holds_the_lock(self) -> None:
        lock = herdr.reboot_lock_path()
        lock.parent.mkdir(parents=True)
        with lock.open("a") as external:
            fcntl.flock(external, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for arguments in (("start", "--name", "solo"), ("resume", "solo", "--session-id", "saved")):
                with self.subTest(arguments=arguments):
                    self.assertEqual(self.call(*arguments, "--cwd", str(self.root)),
                                     (1, "A reboot is running; wait for it to end.\n"))
        self.assertEqual(self.commands(), [])
        self.assertEqual(self.attachments, [])

    def test_launch_server_failure_prints_only_its_message(self) -> None:
        message = f"herdr server for agents did not start; see {self.root}/herdr-server.log"
        with patch.object(herdr, "start_server", side_effect=herdr_types.HerdrFailure(message)):
            self.assertEqual(self.call("start", "--name", "solo", "--cwd", str(self.root)),
                             (1, f"herdr_sessions: {message}\n"))
        self.assertEqual(self.attachments, [])
        self.assertEqual(self.commands(), [])

    def test_start_after_cutover_uses_showrunners_account_for_pane(self) -> None:
        directory = self.numbered_account()
        groups = accounts.groups_file()
        groups.parent.mkdir(parents=True, exist_ok=True)
        _ = groups.write_text(json.dumps({"showrunners": "claude4"}))
        _ = (Path.home() / ".claude.json").write_text("{}")
        self.destination()
        self.assertEqual(self.call("start", "--name", "solo", "--cwd", str(self.root)), (0, ""))
        workspace, = [command for command in self.commands() if command[2:4] == ["workspace", "create"]]
        self.assertIn(f"CLAUDE_CONFIG_DIR={directory}", workspace)
        self.assertIn(f"CLAUDE_CODE_REMOTE_MEMORY_DIR={Path.home() / '.claude'}", workspace)
        self.assertEqual(len(self.agent_starts()), 1)

    def test_start_opens_a_promptless_default_account_tab_in_the_shared_session_and_attaches(self) -> None:
        self.destination(tabs=("other",))
        self.assertEqual(self.call("start", "--name", "solo", "--cwd", str(self.root), "--", "--model", "opus"), (0, ""))
        start, = self.agent_starts()
        self.assertIn(["--session", "agents", "agent", "rename", "w1:p1", "solo"], self.commands())
        self.assertEqual(start, ["--model", "opus", "-n", "solo"])
        self.tab_opened("solo")
        self.assertEqual(self.commands()[-2:], [["--session", "agents", "workspace", "focus", "w1"],
                                                ["--session", "agents", "tab", "focus", "w1:t1"]])
        workspace, = [command for command in self.commands() if command[2:4] == ["workspace", "create"]]
        self.assertIn("HERDR_AGENT_PANE=1", workspace)
        self.assertFalse(any("CLAUDE_CONFIG_DIR=" in value for value in workspace))
        self.assertFalse(any(command[2:4] in (["agent", "prompt"], ["pane", "send-keys"]) for command in self.commands()))
        binary = os.environ["HERDR_BIN"]
        self.assertEqual(self.attachments, [(binary, [binary, "--session", "agents", "client"])])

    def test_start_and_resume_reruns_open_no_second_tab(self) -> None:
        self.destination()
        for verb in ("start", "resume"):
            with self.subTest(verb=verb):
                title = "solo-" + verb
                member = fixture_member("showrunner", name=title)
                pane_reads = self.commands().count(["--session", "agents", "pane", "list"])
                opened: dict[str, object] = {"pane_id": "w1:p1", "workspace_id": "w1", "tab_id": "w1:t1",
                                             "label": title, "terminal_id": "fixture-terminal",
                                             "agent_session": {"value": member.current_session}}
                pane_lists: list[list[dict[str, object]]] = [list[dict[str, object]]() for _ in range(pane_reads + 2)] + [[opened]]
                self.responses["--session agents pane list"] = [
                    CommandResponse(code=0, stdout=json.dumps({"result": {"panes": panes}}))
                    for panes in pane_lists]
                self.responses["--session agents pane process-info --pane w1:p1"] = pane_process_reply(member.current_session)
                self.save()
                arguments = (("start", "--name", title, "--cwd", str(self.root)) if verb == "start" else
                             ("resume", title, "--session-id", member.current_session, "--cwd", str(self.root)))
                starts_before = len(self.agent_starts())
                self.assertEqual(self.call(*arguments), (0, ""))
                workspace = [command for command in self.commands() if command[2:4] == ["workspace", "create"]][-1]
                self.assertEqual(workspace[5], title)
                self.responses["--session agents pane list"] = CommandResponse(code=0, stdout=json.dumps({
                    "result": {"panes": [opened]}}))
                self.save()
                before = self.commands()
                with patch.object(runtime_sessions, "session_liveness",
                                  return_value=runtime_sessions.LiveSessionProcess(998043)):
                    self.assertEqual(self.call(*arguments),
                        (1, f"herdr_sessions: would start a second copy of running session {member.current_session}\n"))
                added = self.commands()[len(before):]
                self.assertFalse(any(command[2:4] in (["workspace", "create"], ["tab", "create"], ["agent", "rename"])
                                     for command in added))
                self.assertEqual(len(self.agent_starts()), starts_before + 1)

    def test_start_inherits_named_account_for_pane(self) -> None:
        directory = self.numbered_account()
        self.destination()
        with (patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(directory), "CLAUDE_CODE_OAUTH_TOKEN": "unrelated"})):
            self.assertEqual(self.call("start", "--name", "solo", "--cwd", str(self.root)), (0, ""))
        workspace, = [command for command in self.commands() if command[2:4] == ["workspace", "create"]]
        self.assertIn(f"CLAUDE_CONFIG_DIR={directory}", workspace)
        self.assertEqual(len(self.agent_starts()), 1)

    def test_generated_name_skips_the_labels_of_open_tabs(self) -> None:
        first = herdr.generated_session_name(self.root.name, "1")
        second = herdr.generated_session_name(self.root.name, "2")
        self.destination(tabs=(first,))
        self.assertEqual(self.call("start", "--cwd", str(self.root)), (0, ""))
        self.assertEqual(self.agent_starts(), [["-n", second]])
        self.tab_opened(second)

    def test_resume_named_account_sends_multiline_file_once_and_preserves_arguments(self) -> None:
        _ = self.enterContext(patch.object(herdr.Herdr, "native_session", return_value="recorded-id"))
        directory = self.numbered_account()
        prompt = self.root / "prompt"
        _ = prompt.write_text("first line\nsecond line\n")
        self.destination()
        transcript = directory / "projects/fixture/recorded-id.jsonl"
        fake_unit_host.process(os.environ, 101, 100, ["claude"], {}, started="fixture-start")
        registry = runtime_sessions.sessions_dir() / "101.json"
        self.responses["--session agents pane process-info --pane w1:p1"] = CommandResponse(
            code=0, stdout=json.dumps({"result": {"process_info": {
                "shell_pid": 100, "foreground_process_group_id": 101,
                "foreground_processes": [{"pid": 101, "name": "claude", "argv": ["claude"]}]}}}),
            write_files={str(registry): json.dumps({"pid": 101, "procStart": "fixture-start",
                "name": "solo", "sessionId": "recorded-id", "updatedAt": 1, "messagingSocketPath": ""})},
        )
        def native_process(pid: int, kind: str) -> herdr.NativeAgentProcess:
            self.assertEqual((pid, kind), (101, "claude"))
            return herdr.NativeAgentProcess(herdr.EnvironmentThread("recorded-id"), "fixture-start", {})
        _ = self.enterContext(patch.object(herdr, "native_process", side_effect=native_process))
        self.responses["--session agents pane read w1:p1 --source visible --format ansi"] = CommandResponse(
            code=0, stdout="────────\n❯ \n────────")
        # This fixture turn is written by the fake command, after launch, not before it.
        original_prompt = herdr.Herdr._prompt  # pyright: ignore[reportPrivateUsage]

        def submitted(client: herdr.Herdr, pane: str, text: str) -> None:
            original_prompt(client, pane, text)
            transcript.parent.mkdir(parents=True, exist_ok=True)
            _ = transcript.write_text(json.dumps({"type": "user", "timestamp": datetime.now(timezone.utc).isoformat(),
                "message": {"role": "user", "content": text}}) + "\n")

        self.save()
        _ = self.enterContext(patch.object(herdr.Herdr, "_prompt", submitted))
        arguments = ("resume", "solo", "--session-id", "recorded-id", "--cwd", str(self.root),
                     "--config-dir", str(directory), "--prompt-file", str(prompt), "--attach", "--",
                     "--model", "opus", "--remote-control", "kept name", "--settings", '{"x":true}')
        original = Path.read_text
        reads: list[Path] = []

        def read(path: Path, encoding: str | None = None) -> str:
            reads.append(path)
            return original(path, encoding=encoding)

        with patch.object(Path, "read_text", read):
            self.assertEqual(self.call(*arguments), (0, ""))
        self.assertEqual(reads.count(prompt), 1)
        start, = self.agent_starts()
        self.assertEqual(start, ["--model", "opus", "--remote-control", "kept name", "--settings", '{"x":true}', "--resume", "recorded-id", "-n", "solo"])
        prompts = [command for command in self.commands() if command[2:4] == ["agent", "prompt"]]
        self.assertEqual(prompts, [["--session", "agents", "agent", "prompt", "w1:p1", script_prompt("first line\nsecond line\n")]])
        self.tab_opened("solo")
        workspace, = [command for command in self.commands() if command[2:4] == ["workspace", "create"]]
        self.assertIn(f"CLAUDE_CONFIG_DIR={directory}", workspace)
        self.assertIn(f"CLAUDE_CODE_REMOTE_MEMORY_DIR={self.root / 'home/.claude'}", workspace)
        self.assertIn("HERDR_AGENT_PANE=1", workspace)

    def test_resume_uses_the_registered_window_unless_the_caller_supplies_one(self) -> None:
        identity = fixture_runtime_id("registered-producer")
        _ = fixture_member("producer", name="producer", runtime_id=identity)
        registry = write_registry(self.root / "models.conf", {"compact_windows": {"producer": "300000"},
                                                              "producer_defaults": {"model": "claude:opus:high"}})
        for explicit, expected in (((), ["--autocompact", "300000"]),
                                   (("--autocompact", "auto"), ["--autocompact", "auto"]),
                                   (("--autocompact=200000",), ["--autocompact=200000"])):
            with self.subTest(explicit=explicit), patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}):
                self.destination()
                self.log.unlink(missing_ok=True)
                self.launches.clear()
                self.assertEqual(self.call("resume", "producer", "--session-id", identity,
                                           "--cwd", str(self.root), "--", *explicit), (0, ""))
                start, = self.agent_starts()
                self.assertEqual(start,
                                 ["--model", "opus", "--effort", "high", *expected, "--resume", identity, "-n", "producer"])

    def test_resume_standalone_session_has_no_role_window(self) -> None:
        identity = fixture_runtime_id("registered-session")
        _ = staff.create_session("solo", identity, staff.SessionLaunchFolder(remote.local_machine(), self.root),
                                 staff.SessionHome(self.root / "home/.claude"))
        _ = write_registry(Path(os.environ["MODELS_CONFIG_FILE"]), {"compact_windows": {"session": "300000"}})
        self.destination()

        code, errors = self.call("resume", "solo", "--session-id", identity, "--cwd", str(self.root))

        self.assertEqual(code, 0, errors)
        start, = self.agent_starts()
        self.assertEqual(start, ["--resume", identity, "-n", "solo"])
        self.assertEqual(errors, "")

    def test_resume_uses_the_configured_model_without_a_unit_window(self) -> None:
        unit = unit_membership("sdlc", "resume-window")
        self.destination()
        self.assertEqual(self.call("resume", "resume-window", "--session-id", unit.current_session,
                                   "--cwd", str(self.root)), (0, ""))
        start, = self.agent_starts()
        self.assertEqual(start, ["--model", "opus", "--effort", "xhigh", "--resume",
                                 unit.current_session, "-n", "resume-window"])

    def test_resume_refuses_an_unreadable_registry_even_with_a_saved_unit_window(self) -> None:
        unit = unit_membership("sdlc", "resume-window")
        registry = Path(os.environ["MODELS_CONFIG_FILE"])
        registry.unlink()
        registry.mkdir()
        autocompact.record(unit.current_session, "300000")
        self.destination()

        code, errors = self.call("resume", "resume-window", "--session-id", unit.current_session,
                                 "--cwd", str(self.root))
        self.assertEqual(code, 1, errors)
        refusal, = errors.splitlines()
        self.assertIn("Is a directory", refusal)
        self.assertIn(str(registry), refusal)
        self.assertEqual(self.commands(), [])
        self.assertEqual(self.agent_starts(), [])

    def test_resume_starts_a_code_mode_takeover_and_binds_the_new_session_before_the_prompt(self) -> None:
        self.check_code_mode_takeover()

    def test_resume_keeps_the_prompt_file_in_the_code_mode_takeover(self) -> None:
        self.check_code_mode_takeover("Review the staging log.\nThen report the outcome.\n")

    def test_resume_retries_the_original_native_id_after_a_takeover(self) -> None:
        self.check_code_mode_takeover(retry=True)

    def test_resume_retries_the_replacement_id_with_the_same_caller_options(self) -> None:
        from scripts.agents import code_mode, stop_resume

        account = self.numbered_account()
        row = unit_membership("sdlc", "resume-window")
        row = staff.set_home(row.id, staff.SessionHome(account))
        replacement = fixture_runtime_id("replacement-with-window")
        transcript = account / "projects" / "fixture" / f"{row.current_session}.jsonl"
        transcript.parent.mkdir(parents=True)
        write_text_atomic(transcript, '{"type":"repl-mode","replMode":false}\n')
        _ = write_registry(Path(os.environ["MODELS_CONFIG_FILE"]),
                           {"roles": {"unit.sdlc/resume-window.code_mode": "true"}}, update=True)
        autocompact.record(row.current_session, "200000")
        autocompact.record(replacement, "300000")
        self.destination()

        def launch(_session: str, _destination: herdr.NewTab, _prepared: herdr.PreparedAgentEnvironment,
                   _kind: str, arguments: list[str], opening: herdr.OpeningPrompt, _timeout: int,
                   **_options: object) -> herdr.AgentLaunched:
            self.assertEqual(arguments[:6], ["--permission-mode", "plan", "--disallowedTools", "Edit,Write",
                                             "--autocompact", "200000"])
            _ = opening.before_prompt(herdr.SessionTranscript(account, replacement))
            return herdr.AgentLaunched("w1:p1", herdr.PromptNotSubmitted("fixture opening interrupted"))

        options = ("--permission-mode", "plan", "--disallowedTools", "Edit,Write")
        command = ("resume", row.name, "--cwd", str(self.root), "--session-id")
        with (patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(self.root / "shutdown")}),
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(herdr, "launch_prepared_agent", side_effect=launch) as started,
              patch.object(stop_resume, "resume",
                           return_value=stop_resume.ClaudeUp(replacement, "w1:p1", "claude4")) as resumed):
            code, errors = self.call(*command, row.current_session, "--", *options)
            self.assertEqual(code, 1)
            self.assertIn("fixture opening interrupted", errors)
            pending = stop_resume.pending_director_opening(row)
            assert isinstance(pending, code_mode.PendingDirectorOpening)
            saved = pending.saved_launch()
            assert saved is not None
            self.assertEqual(saved.options, [*options, "--autocompact", "200000"])
            self.assertEqual(saved.caller_options, list(options))

            code, errors = self.call(*command, replacement, "--", *options[:-1], "Write")
            self.assertEqual(code, 1)
            self.assertIn("launch options differ from the pending takeover", errors)
            resumed.assert_not_called()
            self.assertEqual(self.call(*command, replacement, "--", *options), (0, ""))
            resumed.assert_called_once()

        started.assert_called_once()

    def test_resume_retries_a_saved_opening_after_the_prompt_file_disappears(self) -> None:
        self.check_code_mode_takeover("Review the staging log.\n", retry=True, remove_file=True)

    def test_resume_uses_the_saved_opening_when_the_prompt_file_has_invalid_utf8(self) -> None:
        self.check_code_mode_takeover("Review the staging log.\n", retry=True, corrupt_file=True)

    def test_resume_retires_the_source_pane_before_clearing_the_takeover(self) -> None:
        self.check_code_mode_takeover(retire_source=True)

    def check_code_mode_takeover(self, extra_prompt: str = "", *, retry: bool = False,
                                 remove_file: bool = False, corrupt_file: bool = False,
                                 retire_source: bool = False) -> None:
        from scripts.agents import code_mode, pane_record, stop_resume

        account = self.numbered_account()
        document = self.root / "production.md"
        _ = document.write_text("# Fixture production\n")
        row = fixture_member("showrunner", name="runner", doc=staff.LiveDoc(remote.local_machine(), document))
        if retry:
            row = staff.update_current_session(row.current_session, staff.native_id(fixture_runtime_id("original-director")))
        _ = staff.set_home(row.id, staff.SessionHome(account))
        run = self.root / "director-run"
        row = staff.set_run(row.id, staff.OpenRun(run))
        _ = write_registry(Path(os.environ["MODELS_CONFIG_FILE"]),
                           {"roles": {"showrunner.runner.code_mode": "true"}}, update=True)
        old = row.current_session
        fresh = staff.native_id(fixture_runtime_id("code-mode-takeover-session"))
        transcript = account / "projects" / "fixture" / f"{old}.jsonl"
        original = '{"type":"user","message":{"role":"user","content":"Previous work"}}\n'
        transcript.parent.mkdir(parents=True)
        write_text_atomic(transcript, original)
        options: list[str] = []
        prompt_file = self.root / "prompt"
        if extra_prompt:
            write_text_atomic(prompt_file, extra_prompt)
            options.extend(("--prompt-file", str(prompt_file)))
        self.destination()
        source_pane = "w9:p1"
        terminal = "source-terminal"
        source: herdr.PaneIdentity = {"pane_id": source_pane, "workspace_id": "w9", "session_id": None,
                                     "terminal_id": terminal}
        entry = pane_record.launch(source_pane, old, str(self.root), {"CLAUDE_CONFIG_DIR": str(account)},
                                   ["claude", "-n", row.name])

        def close(pane: str, *, terminal: str) -> bool:
            self.assertEqual((pane, terminal), (source_pane, source["terminal_id"]))
            self.assertIsInstance(stop_resume.pending_director_opening(row), code_mode.PendingDirectorOpening)
            return True

        def launch(session: str, destination: herdr.NewTab, prepared: herdr.PreparedAgentEnvironment,
                   kind: str, agent_arguments: list[str], opening: herdr.OpeningPrompt, timeout_ms: int, *,
                   agent: str, agent_name: str | herdr.AgentNameSource = herdr.AgentNameSource.MEMBER_REFERENCE,
                   configured: member_launch.ConfiguredLaunch | member_launch.LaunchWithoutStaff =
                   member_launch.LAUNCH_WITHOUT_STAFF) -> herdr.AgentLaunched:
            del timeout_ms
            self.assertIsInstance(configured, member_launch.ConfiguredLaunch)
            self.assertEqual((session, destination.title, kind, agent, agent_name),
                             ("agents", row.name, "claude", old, row.name))
            self.assertEqual(prepared.env[code_mode.CODE_MODE_ENV], "1")
            self.assertNotIn("--resume", agent_arguments)
            self.assertNotIn("--remote-control", agent_arguments)
            self.assertEqual(agent_arguments[agent_arguments.index("-n") + 1], row.name)
            self.assertIn(f"/showrunner:produce {document} resume", opening.text)
            self.assertIn(f"Take over session {old}.", opening.text)
            self.assertIn(str(transcript), opening.text)
            self.assertIn(str(run), opening.text)
            if extra_prompt:
                self.assertTrue(opening.text.endswith("\n\n" + extra_prompt))
            self.assertEqual(staff.by_id(row.id), row)
            _ = opening.before_prompt(herdr.SessionTranscript(account, fresh))
            self.assertEqual(staff.authority_snapshot().by_id(row.id), replace(row, current_session=fresh))
            pending = stop_resume.pending_director_opening(row)
            assert isinstance(pending, code_mode.PendingDirectorOpening)
            self.assertEqual(pending.text, opening.text)
            if retire_source:
                write_text_atomic(transcript.with_name(f"{fresh}.jsonl"), '{"type":"repl-mode","replMode":true}\n')
                replacement = pane_record.launch("w1:p1", fresh, str(self.root),
                    {"CLAUDE_CONFIG_DIR": str(account)}, ["claude", "-n", row.name])
                pane_record.save("agents", {source_pane: entry, "w1:p1": replacement}, record=staff.initial_snapshot())
            if retry:
                return herdr.AgentLaunched("w1:p1", herdr.PromptNotSubmitted("fixture opening interrupted"))
            return herdr.AgentLaunched("w1:p1", herdr.PromptSubmitted(datetime.now(timezone.utc)))

        def resume(identity: str, **_options: object) -> stop_resume.ClaudeUp:
            self.assertEqual(identity, row.id)
            current = staff.by_id(row.id)
            assert current is not None
            pending = stop_resume.pending_director_opening(current)
            assert isinstance(pending, code_mode.PendingDirectorOpening)
            self.assertEqual((pending.source, pending.session, current.current_session), (old, fresh, fresh))
            self.assertIn(extra_prompt, pending.text)
            pending.confirm()
            return stop_resume.ClaudeUp(fresh, "w1:p1", "claude4")

        with (ExitStack() as panes,
              patch.object(pane_record, "RECORD_DIR", self.root / "pane-records"),
              patch.object(herdr.Herdr, "close_tab_confirmed", side_effect=close) as closed,
              patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(self.root / "shutdown")}),
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(herdr, "launch_prepared_agent", side_effect=launch) as started,
              patch.object(stop_resume, "resume", side_effect=resume) as resumed):
            if retire_source:
                _ = subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
                _ = panes.enter_context(patch.object(herdr.Herdr, "panes", return_value=[source]))
                _ = panes.enter_context(patch.object(herdr.Herdr, "pane_activity", return_value=herdr.PaneAtShell()))
                _ = panes.enter_context(patch.object(pane_launch, "native_sessions", return_value=set()))
                pane_record.save("agents", {source_pane: entry}, record=staff.initial_snapshot())
            arguments = ("resume", row.name, "--session-id", old, "--cwd", str(self.root),
                         "--config-dir", str(account), *options, "--", "--remote-control", "old name")
            result = self.call(*arguments)
            if retry:
                self.assertIn("fixture opening interrupted", result[1])
                if remove_file:
                    prompt_file.unlink()
                if corrupt_file:
                    _ = prompt_file.write_bytes(b"\xff")
                code, errors = self.call(*arguments)
                self.assertEqual(code, 0, errors)
                if remove_file or corrupt_file:
                    self.assertIn("prompt file is unreadable", errors)
                else:
                    self.assertEqual(errors, "")
                resumed.assert_called_once()
            else:
                self.assertEqual(result, (0, ""))
                resumed.assert_not_called()
            if retire_source:
                closed.assert_called_once_with(source_pane, terminal=terminal)
                self.assertEqual(set(pane_record.read_strict("agents")), {"w1:p1"})
                self.assertIs(stop_resume.pending_director_opening(row), code_mode.DirectorOpeningDelivery.COMPLETE)
        started.assert_called_once()
        self.assertEqual(transcript.read_text(), original)

    def test_resume_uses_saved_code_mode_with_an_unreadable_transcript(self) -> None:
        from scripts.agents import code_mode, pane_record

        account = self.numbered_account()
        row = fixture_member("showrunner", name="fixture-showrunner")
        row = staff.set_home(row.id, staff.SessionHome(account))
        transcript = account / "projects" / "fixture" / f"{row.current_session}.jsonl"
        transcript.parent.mkdir(parents=True)
        write_text_atomic(transcript, "{\n")
        entry = pane_record.launch("w1:p0", row.current_session, str(self.root),
            {"CLAUDE_CONFIG_DIR": str(account), code_mode.CODE_MODE_ENV: "1"}, ["claude", "-n", row.name])
        self.destination()
        with (patch.object(pane_record, "RECORD_DIR", self.root / "pane-records"),
              patch.object(code_mode, "transcript_mode", side_effect=AssertionError("parsed saved launch")),
              patch.object(herdr, "launch_prepared_agent", return_value=herdr.AgentLaunched(
                  "w1:p1", herdr.PromptSubmissionNotRequired())) as launched):
            pane_record.save("agents", {entry["pane_id"]: entry}, record=staff.initial_snapshot())
            self.assertEqual(self.call("resume", row.name, "--session-id", row.current_session,
                                       "--cwd", str(self.root)), (0, ""))
        prepared = cast(herdr.PreparedAgentEnvironment, launched.call_args.args[2])
        arguments = cast(list[str], launched.call_args.kwargs["agent_arguments"])
        self.assertEqual(prepared.env[code_mode.CODE_MODE_ENV], "1")
        self.assertEqual(arguments[-4:], ["--resume", row.current_session, "-n", row.name])
        self.assertNotIn("--remote-control", arguments)

    def test_start_in_the_installed_form_keeps_the_unit_environment(self) -> None:
        from scripts.agents import code_mode

        unit = unit_membership("scenic", "rails")
        _ = staff.set_worktree(unit.id, staff.PresentWorktree(remote.local_machine(), self.root), expected=unit.worktree)
        _ = write_registry(Path(os.environ["MODELS_CONFIG_FILE"]), {"production.claude": {"director": "opus:high"}})
        self.destination()
        prepared = herdr.PreparedAgentEnvironment(self.root, {
            "MODELS_CONFIG_FILE": os.environ["MODELS_CONFIG_FILE"], code_mode.CODE_MODE_ENV: "1", "FIXTURE": "kept",
        })
        with (patch.object(herdr, "prepare_session_environment", return_value=prepared),
              patch.object(herdr, "launch_prepared_agent", return_value=herdr.AgentLaunched(
                  "w1:p1", herdr.PromptSubmissionNotRequired())) as launched):
            self.assertEqual(self.call("start", "--name", "rails", "--cwd", str(self.root),
                                       "--", "--remote-control", "rails"), (0, ""))
        self.assertEqual(launched.call_args.args[2], prepared)
        self.assertEqual(launched.call_args.kwargs["agent_arguments"], ["--remote-control", "rails", "-n", "rails"])

    def test_start_uses_the_qualified_unit_code_mode_setting(self) -> None:
        from scripts.agents import code_mode

        unit = unit_membership("scenic", "rails")
        _ = staff.set_worktree(unit.id, staff.PresentWorktree(remote.local_machine(), self.root), expected=unit.worktree)
        _ = write_registry(Path(os.environ["MODELS_CONFIG_FILE"]),
                           {"roles": {"unit.scenic/rails.code_mode": "true"}}, update=True)
        self.destination()
        with patch.object(herdr, "launch_prepared_agent", return_value=herdr.AgentLaunched(
                "w1:p1", herdr.PromptSubmissionNotRequired())) as launched:
            self.assertEqual(self.call("start", "--name", "rails", "--cwd", str(self.root),
                                      "--", "--remote-control", "rails"), (0, ""))
        prepared = cast(herdr.PreparedAgentEnvironment, launched.call_args.args[2])
        self.assertEqual(prepared.env[code_mode.CODE_MODE_ENV], "1")
        arguments = cast(list[str], launched.call_args.kwargs["agent_arguments"])
        self.assertNotIn("--remote-control", arguments)

    def test_explicit_code_mode_false_clears_the_shell_flag_at_start_and_resume(self) -> None:
        from scripts.agents import code_mode

        unit = unit_membership("scenic", "rails")
        _ = staff.set_worktree(unit.id, staff.PresentWorktree(remote.local_machine(), self.root), expected=unit.worktree)
        _ = write_registry(Path(os.environ["MODELS_CONFIG_FILE"]),
                           {"roles": {"unit.code_mode": "true", "unit.scenic/rails.code_mode": "false"}}, update=True)

        def load(directory: Path, environment: dict[str, str]) -> herdr.nix_env.Loaded:
            return herdr.nix_env.Loaded({**environment, code_mode.CODE_MODE_ENV: "1"}, directory / ".envrc")

        for verb, options, selector in (
            ("start", ("--name", "rails"), []),
            ("resume", ("rails", "--session-id", unit.current_session), ["--resume", unit.current_session]),
        ):
            with (self.subTest(verb=verb), patch.object(herdr.nix_env, "ensure", side_effect=load) as shell,
                  patch.object(code_mode, "ensure_launch", side_effect=AssertionError("Code Mode preparation")),
                  patch.object(herdr, "launch_prepared_agent", return_value=herdr.AgentLaunched(
                      "w1:p1", herdr.PromptSubmissionNotRequired())) as launched):
                self.destination()
                self.assertEqual(self.call(verb, *options, "--cwd", str(self.root),
                                           "--", "--remote-control", "rails"), (0, ""))
                shell.assert_called_once()
                prepared = cast(herdr.PreparedAgentEnvironment, launched.call_args.args[2])
                self.assertNotIn(code_mode.CODE_MODE_ENV, prepared.env)
                self.assertIn(code_mode.CODE_MODE_ENV, prepared.unset_environment)
                self.assertEqual(launched.call_args.kwargs["agent_arguments"],
                                 ["--remote-control", "rails", *selector, "-n", "rails"])

    def test_resume_uses_the_configured_model_and_the_loaded_window(self) -> None:
        unit = unit_membership("sdlc", "resume-window")
        caller_registry = write_registry(Path(os.environ["MODELS_CONFIG_FILE"]), {
            "production.claude": {"director": "sonnet:high"}, "compact_windows": {"unit": "200000"},
        })
        target_registry = write_registry(self.root / "target-models.conf", {
            "compact_windows": {"unit": "300000"},
        })
        read = models_registry.registry_text

        def load_target(folder: Path, base_env: dict[str, str]) -> herdr.nix_env.Loaded:
            self.assertEqual(folder, self.root)
            self.assertEqual(base_env["MODELS_CONFIG_FILE"], str(caller_registry))
            return herdr.nix_env.Loaded({**base_env, "MODELS_CONFIG_FILE": str(target_registry)}, self.root / ".envrc")

        def change_registry(path: Path | None = None) -> str:
            snapshot = read(path)
            if path == target_registry:
                _ = write_registry(target_registry, {"compact_windows": {"unit": "100000"}}, update=True)
            return snapshot

        self.destination()
        with (patch.object(herdr.nix_env, "ensure", side_effect=load_target) as load,
              patch.object(models_registry, "registry_text", side_effect=change_registry) as registry_read):
            self.assertEqual(self.call("resume", "resume-window", "--session-id", unit.current_session,
                                       "--cwd", str(self.root)), (0, ""))
        load.assert_called_once()
        self.assertEqual([entry.args for entry in registry_read.call_args_list], [(caller_registry,), (target_registry,)])
        start, = self.agent_starts()
        self.assertEqual(start,
            ["--model", "sonnet", "--effort", "high", "--autocompact", "300000", "--resume",
             unit.current_session, "-n", "resume-window"])
        self.assertFalse(any("MODELS_LAUNCH_CONFIGURATION" in argument for argument in start))

    def test_resume_with_a_missing_prompt_file_starts_an_ordinary_session(self) -> None:
        self.destination()
        code, errors = self.call("resume", "solo", "--session-id", "recorded", "--cwd", str(self.root),
                                 "--prompt-file", str(self.root / "missing-prompt"))
        self.assertEqual(code, 0, errors)
        self.assertIn("prompt file is unreadable", errors)
        self.assertEqual(self.agent_starts(), [["--resume", "recorded", "-n", "solo"]])
        self.assertFalse(any(command[2:4] == ["agent", "prompt"] for command in self.commands()))

    def test_resume_without_prompt_or_attach_leaves_user_input_untouched(self) -> None:
        self.destination()
        with patch.object(os, "execvp") as execute:
            self.assertEqual(self.call("resume", "solo", "--session-id", "recorded", "--cwd", str(self.root)), (0, ""))
        execute.assert_not_called()
        self.assertEqual(len(self.agent_starts()), 1)
        self.assertFalse(any(command[2:4] == ["agent", "prompt"] for command in self.commands()))



if __name__ == "__main__":
    _ = unittest.main()
