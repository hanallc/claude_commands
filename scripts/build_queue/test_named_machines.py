"""List 845, List 2602: only a producer session can ask the queue for a run on named machines."""
from __future__ import annotations

from contextlib import redirect_stderr
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import cached_property
import hashlib
import io
import itertools
import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import tempfile
import threading
from collections.abc import Callable, Iterator
from queue import SimpleQueue
from typing import cast, override
import unittest
from unittest import mock
import uuid

from scripts.build_queue import admission_alerts
from scripts.build_queue import admission_client as client
from scripts.build_queue import admission_service as service
from scripts.build_queue import admission_protocol as wire
from scripts.build_queue import admission_records, execution_identity, machine_pin_client, named_machines, placement
from scripts.build_queue import memory_feed, queue_place, queue_snapshot
from scripts.build_queue.admission_records import GIB
from scripts.build_queue.admission_test_support import AdmissionFixture
from scripts.build_queue.admission_wire import NAMED_MACHINES_RULE
from scripts.build_queue.named_machines import local_machine
from scripts.build_queue.memory_feed_test_support import MemoryFeedFixture, fixture_published_view
from scripts.build_queue.placement_test_support import (PlacementFixture, assignment_for, authorize_mac, local_candidate,
                                                        mac_linux_candidate, mac_linux_fixture, placement_request,
                                                        publish_candidate)
from scripts.build_queue.queue_fixture import write_process
from scripts.build_targets import build_targets, target_config
from scripts.build_targets.test_targets import fixture_mac_mirror
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, write_config_fixture, write_pressure_reading
from scripts.mac_test import claim_state, eligibility
from scripts.direct.verify_machine_pin_test_support import ENV_NEEDS_MAC_PIN, PARSER_FUNCTIONS
from scripts.lib import build_folders, unit_runs
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import staff

PRODUCER_SESSION = str(uuid.UUID(int=1))
UNIT_SESSION = str(uuid.UUID(int=2))
UNKNOWN_SESSION = str(uuid.UUID(int=3))
# Fixture pids sit far above a live pid range, so no real relay or process matches them.
CLAUDE_PID = 4_100_001
SHELL_PID = 4_100_002
CODEX_PID = 4_100_003
TOOL_PID = 4_100_004
SUPERVISOR_PID = 4_100_005


def staff_row(kind: staff.Kind, name: str, session: str) -> staff.StaffRow:
    return staff.StaffRow(staff.StaffId(str(uuid.uuid5(uuid.NAMESPACE_URL, name))), kind, name, staff.STAFF_ROOT,
                          current_session=staff.StaffId(session))


SHOWRUNNER_SESSION = str(uuid.UUID(int=4))
REFUSAL_HEAD = NAMED_MACHINES_RULE + " "
ROWS = {PRODUCER_SESSION: staff_row("producer", "bob", PRODUCER_SESSION),
        SHOWRUNNER_SESSION: staff_row("showrunner", "builds", SHOWRUNNER_SESSION),
        UNIT_SESSION: staff_row("unit", "verify", UNIT_SESSION)}
OWNERS = {str(row.id): row for row in ROWS.values()}


@dataclass(frozen=True)
class ProcessChain:
    """A private /proc tree and session registry."""

    proc: Path
    sessions: Path

    def claude(self, session: str, *, record_start: str = "500", entrypoint: str = "cli") -> None:
        write_process(self.proc, CLAUDE_PID, parent=1, start="500", name="claude")
        _ = (self.sessions / f"{CLAUDE_PID}.json").write_text(json.dumps({
            "sessionId": session, "name": "fixture", "pid": CLAUDE_PID, "procStart": record_start,
            "messagingSocketPath": "", "updatedAt": 1, "formerNames": [], "tmux": "", "entrypoint": entrypoint}))

    def detached(self, owner: str, *, supervisor: int = SUPERVISOR_PID, supervisor_started: str = "700",
                 folder: Path | None = None) -> None:
        """A detached run: the supervisor's parent is the user manager, and the tool holds its record path.

        With `role`, each staff row's open run is the chain folder. An empty start time leaves the field out of the record.
        """
        record = (folder or self.sessions.parent) / "detached_runs" / "run-1.json"
        record.parent.mkdir(parents=True, exist_ok=True)
        _ = record.write_text(json.dumps({
            "run_id": "run-1", "status": "running", "session_dir": str(record.parent.parent), "worker": "fixture",
            "staff_id": owner, "label": "pair", "command": ["copies.py"], "log": "log", "started_at": 1.0,
            "pid": supervisor, "director_dir": "", "done_message_file": "",
            **({"supervisor_started": supervisor_started} if supervisor_started else {})}))
        write_process(self.proc, SUPERVISOR_PID, parent=1, start="700", name="python3")
        write_process(self.proc, TOOL_PID, parent=SUPERVISOR_PID, name="python3")
        _ = (self.proc / str(TOOL_PID) / "environ").write_bytes(
            f"HOME=/home/fixture\0{named_machines.DETACHED_RECORD_ENVIRONMENT}={record}\0".encode())

    def python(self, pid: int, parent: int, *words: str, cwd: Path | None = None) -> None:
        """A Python process with this command line below the parent."""
        write_process(self.proc, pid, parent=parent, name="python3")
        _ = (self.proc / str(pid) / "cmdline").write_bytes(b"".join(f"{word}\0".encode() for word in ("/bin/python3", *words)))
        if cwd is not None:
            (self.proc / str(pid) / "cwd").symlink_to(cwd)

    def role(self, pid: int) -> named_machines.CallerRole:
        def owner(staff_id: str) -> staff.StaffRow | None:
            row = OWNERS.get(staff_id)
            return None if row is None else replace(row, run=staff.OpenRun(self.sessions.parent))

        return self.role_from(pid, owner)

    def role_from(self, pid: int, owner: named_machines.MemberReader) -> named_machines.CallerRole:
        """The role when the staff rows come from this reader; the rows of OWNERS have no open run."""
        return named_machines.caller_role(pid, proc=self.proc, sessions=self.sessions, member=ROWS.get, owner=owner)


def private_chain(case: unittest.TestCase) -> ProcessChain:
    """A process chain in a private folder, which also holds the staff run folders."""
    folder = Path(case.enterContext(tempfile.TemporaryDirectory()))
    (folder / "sessions").mkdir()
    _ = case.enterContext(mock.patch.object(unit_runs, "state_dir", return_value=folder / "state"))
    return ProcessChain(folder / "proc", folder / "sessions")


class CallerRoleTests(unittest.TestCase):
    def chain(self) -> ProcessChain:
        return private_chain(self)

    def test_only_a_complete_unmarked_terminal_chain_proves_a_user(self) -> None:
        chain = self.chain()
        tool = chain.proc / str(TOOL_PID)
        shell = chain.proc / str(SHELL_PID)
        parent = chain.proc / str(SUPERVISOR_PID)
        write_process(chain.proc, TOOL_PID, parent=SHELL_PID, name="python3")
        _ = (tool / "environ").write_bytes(b"")

        def write_shell(terminal: bool, marker: str = "") -> None:
            write_process(chain.proc, SHELL_PID, parent=SUPERVISOR_PID, name="zsh")
            if terminal:
                stat = shell / "stat"
                _ = stat.write_text(stat.read_text().replace(" 0 0 0 ", " 0 0 9 ", 1))
            _ = (shell / "environ").write_text(marker)

        with (mock.patch.object(os, "getpid", return_value=TOOL_PID),
              mock.patch.object(named_machines, "sessions_directory", return_value=chain.sessions)):
            members = staff.StaffSnapshot(tuple(ROWS.values()))
            for name, marker, group, terminal, allowed in (
                ("systemd", "", "run-p1-i2.scope", True, True),
                ("login", "", "session-1.scope", True, True),
                ("sshd-session", "", "session-1.scope", True, True),
                ("ssh", "", "", True, True), ("systemd-run", "", "", True, True),
                ("bash", "CODEX_THREAD_ID=worker", "", True, False),
                ("bash", "CLAUDE_CODE_SESSION_ID=agent", "", True, False),
                ("nohup", "UNIT_RUN_DIR=worker", "", True, False),
                ("setsid", "UNIT_SESSION_DIR=agent", "", True, False),
                ("bash", "PLAN_DELEGATE_BOARD_DIR=board", "", True, False),
                ("bash", "PLAN_DELEGATE_SESSION_DIR=session", "", True, False),
                ("bash", "UNIT_DETACHED_RECORD=missing", "", True, False),
                ("claude", "", "", True, False), ("codex-code-mode", "", "", True, False),
                ("bash", "", "", False, False), ("sshd-session", "", "", False, False),
                ("systemd", "", "run-x.service", False, False),
            ):
                with self.subTest(parent=name, marker=marker, group=group, terminal=terminal):
                    write_process(chain.proc, SUPERVISOR_PID, name=name)
                    write_shell(terminal, marker)
                    for folder in (tool, shell, parent):
                        _ = (folder / "cgroup").write_text(f"0::/user.slice/app.slice/{group}")
                    caller = named_machines.hold_caller(members, proc=chain.proc)
                    self.assertEqual(isinstance(caller, named_machines.UserTerminal), allowed)
            write_shell(True)
            self.assertIsInstance(named_machines.hold_caller(members, proc=chain.proc), named_machines.UserTerminal)
            (tool / "environ").unlink()
            self.assertIsInstance(named_machines.hold_caller(members, proc=chain.proc), named_machines.NotProducer)
            _ = (tool / "environ").write_bytes(b"")
            (parent / "stat").unlink()
            self.assertIsInstance(named_machines.hold_caller(members, proc=chain.proc), named_machines.NotProducer)

    def test_a_command_below_the_editor_is_a_command_of_the_user(self) -> None:
        editor = Path("/home/fixture/zed-editor")
        for name, programs, shell_name, allowed in (
            ("the editor", {SUPERVISOR_PID: str(editor)}, "zsh", True),
            ("an editor with a newer program on disk", {SUPERVISOR_PID: f"{editor} (deleted)"}, "zsh", True),
            ("another program with the name of the editor", {SUPERVISOR_PID: "/tmp/zed-editor"}, "zsh", False),
            ("a Claude session between them", {SUPERVISOR_PID: str(editor)}, "claude", False),
            ("a Codex worker between them", {SUPERVISOR_PID: str(editor)}, "codex-code-mode", False),
            ("a program that the check cannot read", {SHELL_PID: None, SUPERVISOR_PID: str(editor)}, "zsh", False),
        ):
            with self.subTest(name):
                chain = self.chain()
                for pid, parent, process in ((TOOL_PID, SHELL_PID, "cargo"), (SHELL_PID, SUPERVISOR_PID, shell_name),
                                             (SUPERVISOR_PID, 1, "zed-editor")):
                    write_process(chain.proc, pid, parent=parent, name=process)
                    program = programs.get(pid, "/usr/bin/fixture")
                    if program is not None:
                        (chain.proc / str(pid) / "exe").symlink_to(program)
                    # An agent can open the editor, so its variables prove nothing.
                    _ = (chain.proc / str(pid) / "environ").write_text("CLAUDE_CODE_SESSION_ID=agent")

                def user(start: str) -> bool:
                    return named_machines.user_command(TOOL_PID, start, proc=chain.proc, sessions=chain.sessions,
                                                       editor=editor)

                self.assertEqual(user(str(TOOL_PID)), allowed)
                self.assertFalse(user("another start"))

    def test_a_command_at_a_terminal_is_a_command_of_the_user(self) -> None:
        for name, marker, allowed in (("zsh", "", True), ("zsh", "CLAUDE_CODE_SESSION_ID=agent", False),
                                      ("claude", "", False)):
            with self.subTest(name=name, marker=marker):
                chain = self.chain()
                write_process(chain.proc, TOOL_PID, parent=SHELL_PID, name="cargo")
                write_process(chain.proc, SHELL_PID, parent=SUPERVISOR_PID, name=name)
                write_process(chain.proc, SUPERVISOR_PID, name="sshd-session")
                stat = chain.proc / str(SHELL_PID) / "stat"
                _ = stat.write_text(stat.read_text().replace(" 0 0 0 ", " 0 0 9 ", 1))
                for pid in (TOOL_PID, SHELL_PID, SUPERVISOR_PID):
                    _ = (chain.proc / str(pid) / "environ").write_text(marker)
                    _ = (chain.proc / str(pid) / "cgroup").write_text("0::/user.slice/session-1.scope")
                self.assertEqual(named_machines.user_command(TOOL_PID, str(TOOL_PID), proc=chain.proc,
                                                             sessions=chain.sessions), allowed)

    def test_a_producer_session_on_the_chain_is_proved(self) -> None:
        chain = self.chain()
        chain.claude(PRODUCER_SESSION)
        write_process(chain.proc, SHELL_PID, parent=CLAUDE_PID, name="zsh")
        write_process(chain.proc, TOOL_PID, parent=SHELL_PID, name="python3")
        self.assertEqual(chain.role(TOOL_PID), named_machines.ProducerCaller("bob"))

    def test_a_unit_session_is_named_by_kind_and_name(self) -> None:
        chain = self.chain()
        chain.claude(UNIT_SESSION)
        write_process(chain.proc, TOOL_PID, parent=CLAUDE_PID, name="python3")
        self.assertEqual(chain.role(TOOL_PID), named_machines.NotProducer(
            "the unit verify", str(ROWS[UNIT_SESSION].id), session_id=str(ROWS[UNIT_SESSION].current_session),
            staff_id=str(ROWS[UNIT_SESSION].id)))

    def test_a_showrunner_session_is_not_a_producer(self) -> None:
        chain = self.chain()
        chain.claude(SHOWRUNNER_SESSION)
        write_process(chain.proc, TOOL_PID, parent=CLAUDE_PID, name="python3")
        self.assertEqual(chain.role(TOOL_PID), named_machines.NotProducer(
            "the showrunner builds", str(ROWS[SHOWRUNNER_SESSION].id),
            session_id=str(ROWS[SHOWRUNNER_SESSION].current_session), staff_id=str(ROWS[SHOWRUNNER_SESSION].id)))

    def test_a_codex_worker_below_a_producer_is_refused(self) -> None:
        chain = self.chain()
        chain.claude(PRODUCER_SESSION)
        write_process(chain.proc, CODEX_PID, parent=CLAUDE_PID, name="codex-code-mode")
        write_process(chain.proc, TOOL_PID, parent=CODEX_PID, name="python3")
        self.assertEqual(chain.role(TOOL_PID), named_machines.NotProducer("a Codex worker"))

        worker = replace(staff_row("worker", "child", UNKNOWN_SESSION), parent=staff.ReportsTo(ROWS[UNIT_SESSION].id))
        members = staff.StaffSnapshot((*ROWS.values(), worker))
        with (mock.patch.object(os, "getpid", return_value=TOOL_PID),
              mock.patch.object(named_machines, "sessions_directory", return_value=chain.sessions)):
            _ = (chain.proc / str(CODEX_PID) / "environ").write_text(f"CODEX_THREAD_ID={PRODUCER_SESSION}")
            for thread, expected in (("", ROWS[PRODUCER_SESSION]), (UNKNOWN_SESSION, worker),
                                     ("absent", named_machines.NotProducer("a Codex worker"))):
                with self.subTest(thread=thread):
                    _ = (chain.proc / str(TOOL_PID) / "environ").write_text(f"CODEX_THREAD_ID={thread}")
                    self.assertEqual(named_machines.hold_caller(members, proc=chain.proc), expected)
                    self.assertEqual(chain.role(TOOL_PID), named_machines.NotProducer("a Codex worker"))

    def test_a_detached_run_is_proved_by_its_run_record(self) -> None:
        bob = str(ROWS[PRODUCER_SESSION].id)
        verify = str(ROWS[UNIT_SESSION].id)
        cases: dict[str, tuple[str, int, str, named_machines.CallerRole]] = {
            "a producer run": (bob, SUPERVISOR_PID, "700", named_machines.ProducerCaller("bob")),
            "a unit run": (verify, SUPERVISOR_PID, "700", named_machines.NotProducer(
                "the unit verify", verify, session_id=str(ROWS[UNIT_SESSION].current_session), staff_id=verify)),
            "no staff row": (str(uuid.UUID(int=9)), SUPERVISOR_PID, "700",
                             named_machines.NotProducer("a detached run with no staff row")),
            "a record of another supervisor": (bob, SUPERVISOR_PID + 1, "700", named_machines.NotProducer(
                "a detached run whose supervisor is not on its process chain")),
            "a reused supervisor pid": (bob, SUPERVISOR_PID, "999", named_machines.NotProducer(
                "a detached run whose supervisor is not on its process chain")),
            "a record with no supervisor yet": (bob, 0, "", named_machines.NotProducer(
                "a detached run whose supervisor is not on its process chain")),
        }
        chain = self.chain()
        for label, (owner, supervisor, started, role) in cases.items():
            with self.subTest(label):
                chain.detached(owner, supervisor=supervisor, supervisor_started=started)
                self.assertEqual(chain.role(TOOL_PID), role)
        with self.subTest("a producer record outside the producer's run folder"):
            # The record path is an environment value of the caller (bob 15:01, point 4).
            chain.detached(bob, folder=chain.sessions.parent / "elsewhere")
            self.assertEqual(chain.role(TOOL_PID), named_machines.NotProducer(
                "a detached run whose record is not in the run folder of its staff row"))

    def test_a_worker_run_record_in_the_run_folder_of_its_unit_is_proved(self) -> None:
        """List 2762: a worker's detached run keeps its record in the open run folder of the unit it reports to."""
        chain = self.chain()
        unit_folder, elsewhere = chain.sessions.parent / "unit-run", chain.sessions.parent / "elsewhere"
        unit, other_unit = ROWS[UNIT_SESSION], ROWS[SHOWRUNNER_SESSION]
        rows = {str(unit.id): replace(unit, run=staff.OpenRun(unit_folder)),
                str(other_unit.id): replace(other_unit, run=staff.OpenRun(elsewhere))}

        def worker(name: str, parent: staff.StaffRow) -> staff.StaffRow:
            row = replace(staff_row("worker", name, str(uuid.uuid5(uuid.NAMESPACE_URL, name + "-session"))),
                          parent=staff.ReportsTo(parent.id), run=staff.OpenRun(chain.sessions.parent / name))
            rows[str(row.id)] = row
            return row

        own, foreign = worker("verify-w1", unit), worker("builds-w1", other_unit)

        def role() -> named_machines.CallerRole:
            return named_machines.caller_role(TOOL_PID, proc=chain.proc, sessions=chain.sessions, member=ROWS.get,
                                              owner=rows.get)

        outside = named_machines.NotProducer("a detached run whose record is not in the run folder of its staff row")
        with self.subTest("the record in the unit's run folder"):
            chain.detached(str(own.id), folder=unit_folder)
            proved = role()
            assert isinstance(proved, named_machines.NotProducer), proved
            self.assertEqual(proved.reason, "the worker verify-w1")
        with self.subTest("the record in the worker's own run folder"):
            chain.detached(str(own.id), folder=chain.sessions.parent / "verify-w1")
            kept = role()
            assert isinstance(kept, named_machines.NotProducer), kept
            self.assertEqual(kept.reason, "the worker verify-w1")
        for label, row, folder in (("the record in another folder", own, elsewhere / "nested"),
                                   ("the record of another unit's worker", foreign, unit_folder)):
            with self.subTest(label):
                chain.detached(str(row.id), folder=folder)
                self.assertEqual(role(), outside)

    def test_a_run_record_in_the_own_staff_folder_is_proved(self) -> None:
        """A showrunner with no open run keeps its records in its staff folder; a run can start before the open run."""
        chain = self.chain()
        builds = ROWS[SHOWRUNNER_SESSION]
        builds_id = str(builds.id)
        chain.detached(builds_id, folder=unit_runs.staff_run_folder(builds_id))
        proved = named_machines.NotProducer("the showrunner builds", builds_id,
                                            session_id=str(builds.current_session), staff_id=builds_id)
        self.assertIsInstance(builds.run, staff.NoRun)
        with self.subTest("no open run"):
            self.assertEqual(chain.role_from(TOOL_PID, OWNERS.get), proved)
        with self.subTest("an open run that started later"):
            self.assertEqual(chain.role(TOOL_PID), proved)

    def test_a_producer_record_in_its_own_staff_folder_is_refused(self) -> None:
        chain = self.chain()
        bob = str(ROWS[PRODUCER_SESSION].id)
        chain.detached(bob, folder=unit_runs.staff_run_folder(bob))
        self.assertEqual(chain.role_from(TOOL_PID, OWNERS.get), named_machines.NotProducer(
            "a detached run whose record is not in the run folder of its staff row"))

    def test_a_run_record_in_the_staff_folder_of_another_row_is_refused(self) -> None:
        chain = self.chain()
        unit, showrunner = ROWS[UNIT_SESSION], ROWS[SHOWRUNNER_SESSION]
        worker = replace(staff_row("worker", "verify-w1", UNKNOWN_SESSION), parent=staff.ReportsTo(unit.id))
        rows = {**OWNERS, str(worker.id): worker}
        for label, named in (("a showrunner in the folder of a unit", showrunner),
                             ("a worker in the folder of its parent", worker)):
            with self.subTest(label):
                chain.detached(str(named.id), folder=unit_runs.staff_run_folder(str(unit.id)))
                self.assertEqual(chain.role_from(TOOL_PID, rows.get), named_machines.NotProducer(
                    "a detached run whose record is not in the run folder of its staff row"))

    def test_only_the_nightly_service_cgroup_is_in_the_service(self) -> None:
        unit = f"/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/app.slice"
        cases = {
            "the nightly timer": (f"{unit}/claude-nightly.service", True),
            "the nightly name in the system tree": ("/system.slice/claude-nightly.service", False),
            "the nightly name in another user's tree": (
                f"/user.slice/user-{os.getuid() + 1}.slice/user@{os.getuid() + 1}.service/app.slice/claude-nightly.service", False),
            "a unit session": (f"{unit}/app-agents.slice/run-p1-i2.scope", False),
            "a look-alike service name": (f"{unit}/evil-claude-nightly.service", False),
            "a scope below the nightly service": (f"{unit}/claude-nightly.service/run-p1-i2.scope", False),
        }
        for label, (cgroup, inside) in cases.items():
            with self.subTest(label):
                chain = self.chain()
                write_process(chain.proc, TOOL_PID, parent=1, name="python3")
                _ = (chain.proc / str(TOOL_PID) / "cgroup").write_text(f"0::{cgroup}\n")
                self.assertEqual(named_machines.in_service(TOOL_PID, proc=chain.proc), inside)
        with self.subTest("an unreadable cgroup"):
            chain = self.chain()
            write_process(chain.proc, TOOL_PID, parent=1, name="python3")
            self.assertFalse(named_machines.in_service(TOOL_PID, proc=chain.proc))

    def test_only_the_cgroup_of_a_mac_job_service_is_a_mac_job(self) -> None:
        # A caller can write its command words; the full cgroup path is the proof (bob 16:14 and 17:00, E1 blocker 1).
        smoke = ("/home/fixture/.claude/scripts/mac_test/mac_queue_run.py", "--kind", "run", "--lifecycle-script",
                 "/home/fixture/.claude/scripts/production/mac_run.sh", "--", "/repo", "abc", "60")
        cases = {
            "the nightly service": (named_machines.NIGHTLY_CGROUP, True),
            "the folder sweep service": ("/system.slice/build-folder-sweep.service", True),
            "the nightly name in the system tree": (f"/system.slice/{named_machines.NIGHTLY_SERVICE}", False),
            "the folder sweep name in the user tree": (
                f"/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/app.slice/build-folder-sweep.service", False),
            "a session with the Mac smoke words": ("/user.slice/app-agents.slice/session.scope", False),
        }
        for label, (cgroup, job) in cases.items():
            with self.subTest(label):
                chain = self.chain()
                chain.claude(UNIT_SESSION)
                chain.python(SHELL_PID, CLAUDE_PID, *smoke)
                write_process(chain.proc, TOOL_PID, parent=SHELL_PID, name="python3")
                _ = (chain.proc / str(TOOL_PID) / "cgroup").write_text(f"0::{cgroup}\n")
                self.assertEqual(chain.role(TOOL_PID), named_machines.NotProducer(
                    "the unit verify", str(ROWS[UNIT_SESSION].id), mac_job=job,
                    session_id=str(ROWS[UNIT_SESSION].current_session), staff_id=str(ROWS[UNIT_SESSION].id)))

    def test_no_proof_is_refused(self) -> None:
        cases = {
            "no staff row": (UNKNOWN_SESSION, "500", "cli", "a session with no staff row"),
            "a reused pid": (PRODUCER_SESSION, "999", "cli", "no Claude session on its process chain"),
            "a headless run": (PRODUCER_SESSION, "500", "sdk-cli", "no Claude session on its process chain"),
        }
        chain = self.chain()
        for label, (session, record_start, entrypoint, reason) in cases.items():
            with self.subTest(label):
                chain.claude(session, record_start=record_start, entrypoint=entrypoint)
                write_process(chain.proc, TOOL_PID, parent=CLAUDE_PID, name="python3")
                self.assertEqual(chain.role(TOOL_PID), named_machines.NotProducer(reason))
        with self.subTest("a gone process"):
            self.assertEqual(chain.role(TOOL_PID + 1),
                             named_machines.NotProducer("a process that is gone or unreadable"))


@dataclass
class ServiceCase:
    """An admission service whose caller role the test sets, and the peer pids it read."""

    fixture: AdmissionFixture
    peers: list[int] = field(default_factory=list)

    def role_for(self, role: named_machines.CallerRole) -> None:
        def read(pid: int) -> named_machines.CallerRole:
            self.peers.append(pid)
            return role

        self.fixture.caller_role = read

    def request(self, *, route: target_config.StepRoute = target_config.ANY_ELIGIBLE_TARGET,
                names: tuple[str, ...] | None = ("natedev", "mac-linux"),
                command: tuple[str, ...] | None = None,
                facts: tuple[wire.StepFactWord, ...] = ()) -> wire.PlacementRequest:
        request = readable(placement_request(self.fixture), self.fixture.root)
        targets = None if names is None else placement.GateTargets(names, ())
        constraints = request.constraints if command is None else replace(request.constraints, command=command)
        return replace(request, identity=replace(request.identity, gate_targets=targets, facts=facts),
                       route=route, constraints=constraints)

    def replies(self, request: wire.PlacementRequest) -> list[wire.Reply]:
        peer, other = socket.socketpair()
        with peer, other:
            connection = service.Connection(peer)
            # The service reads each request line from the socket and keeps the digest of its bytes.
            connection.placement_request_digest = hashlib.sha256(wire.encode_request(request).encode()).digest()
            return self.fixture.server.handle_request(request, connection)


def readable(request: wire.PlacementRequest, root: Path) -> wire.PlacementRequest:
    """A step whose repository folder and command kind the queue can read (bob 22:29, K3)."""
    kind = request.constraints.command_kind
    return replace(request, constraints=replace(request.constraints, repository=str(root),
        command_kind="test" if isinstance(kind, placement.CommandKindNotSent) else kind))


def named_refusals(replies: list[wire.Reply]) -> list[str]:
    return [reply.reason for reply in replies if isinstance(reply, wire.Refused) and reply.reason.startswith(NAMED_MACHINES_RULE)]


class NamedMachineServiceTests(unittest.TestCase):
    def service(self) -> ServiceCase:
        return ServiceCase(self.enterContext(AdmissionFixture()))

    def test_a_caller_route_names_no_machine(self) -> None:
        # No caller word names a machine; the route alone asks for nothing (L2602 part a).
        case = self.service()
        case.role_for(named_machines.NotProducer("a Codex worker"))
        cases = {
            "a pin route": case.request(names=None, route=target_config.PinnedTarget("mac-linux")),
            "a local route": case.request(names=None, route=target_config.LocalRequired("requires local files")),
            "a tree write the command proves": case.request(
                names=None, facts=("tree-write",), command=("cargo", "clippy", "--fix")),
        }
        for label, request in cases.items():
            with self.subTest(label):
                self.assertEqual(named_refusals(case.replies(request)), [])

    def test_a_gate_with_one_configured_target_names_no_machine(self) -> None:
        # Live Dec 12: the natedev lane was 0 and Mac Linux was off, so a merge gate had only claude-aws.
        case = self.service()
        case.role_for(named_machines.NotProducer("the unit natemerge"))
        route = target_config.PinnedTarget("claude-aws")
        self.assertEqual(named_refusals(case.replies(case.request(names=("claude-aws",), route=route))), [])

    def test_the_queue_makes_the_candidates_and_the_selection(self) -> None:
        # The client's candidates, selection and settings files name no machine; the queue makes them (List 2760).
        case = self.service()
        case.role_for(named_machines.NotProducer("the unit verify"))
        request = case.request(names=None)
        queue_made = (*request.constraints.candidates, replace(request.constraints.candidates[0], destination=replace(
            request.constraints.candidates[0].destination, provider="local", target="natedev", host="natedev")))
        pins: list[str] = []

        def made(_: wire.PlacementRequest, pin: str) -> tuple[placement.PlacementCandidate, ...]:
            pins.append(pin)
            return queue_made

        case.fixture.step_candidates = made
        caller = replace(request, constraints=replace(request.constraints, selection=placement.PinnedHost("mac")))
        self.assertEqual(named_refusals(case.replies(caller)), [])
        saved = case.fixture.server.placement_requests[request.episode].constraints
        self.assertEqual((saved.candidates, saved.selection, pins), (queue_made, placement.ConfiguredOrder(), [""]))

    def test_the_configured_default_and_a_producer_pass(self) -> None:
        cases = {
            "configured default": named_machines.NotProducer("the unit verify"),
            "producer": named_machines.ProducerCaller("bob"),
        }
        for label, role in cases.items():
            with self.subTest(label):
                case = self.service()
                case.role_for(role)
                self.assertEqual(named_refusals(case.replies(case.request())), [])

    def test_a_removed_config_file_refuses_the_request_and_the_service_keeps_serving(self) -> None:
        case = self.service()
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        chain = ProcessChain(directory / "proc", directory / "sessions")
        chain.proc.mkdir()
        chain.sessions.mkdir()
        chain.claude(PRODUCER_SESSION)
        write_process(chain.proc, TOOL_PID, parent=CLAUDE_PID, name="python3")
        config = directory / "config"
        config.mkdir()
        retries = config / "session_retries.conf"
        settings = (Path(__file__).resolve().parents[2] / "config" / retries.name).read_text()
        _ = retries.write_text(settings)
        self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(config)}))
        removed: list[bool] = []

        def read(_: int) -> named_machines.CallerRole:
            if not removed:
                retries.unlink()
                removed.append(True)
            return chain.role(TOOL_PID)

        case.fixture.caller_role = read
        # The queue reads the caller's role for a step whose configuration it cannot read.
        request = case.request(names=None)
        request = replace(request, constraints=replace(request.constraints, repository="hana"))
        refusal, = named_refusals(case.replies(request))
        self.assertIn("the caller is unproved: the session registry is unreadable (", refusal)
        self.assertIn("session_retries.conf", refusal)
        _ = retries.write_text(settings)
        self.assertEqual(named_refusals(case.replies(request)), [])

        # A gate's request names its targets, so the queue reads no caller role for it.
        case = self.service()
        case.role_for(named_machines.NotProducer("the unit verify"))
        self.assertEqual(named_refusals(case.fixture.server.handle_request(case.request())), [])
        self.assertEqual(case.peers, [])


MAC_FACT_REFUSAL = (REFUSAL_HEAD + "This run asks for macos, and the queue cannot prove it: it is not a Mac job of the "
                    + "code (the nightly run or the folder sweep), no earlier lint step of this "
                    + "run failed on the Mac, and it is not a lint step under a natedev hold.")


def needs(request: wire.PlacementRequest, fact: wire.StepFactWord) -> wire.PlacementRequest:
    """The request with the step fact that the code of the step sends (List 2760)."""
    return replace(request, identity=replace(request.identity, facts=(fact,)))


class StepFactProofTests(unittest.TestCase):
    """List 2602 (bob, Dec 9 09:21): the queue proves each step fact from the run's own earlier steps."""

    @cached_property
    def fixture(self) -> PlacementFixture:
        return self.enterContext(PlacementFixture())

    def unit_step(self, request: wire.PlacementRequest, *, mac_job: bool = False, session: str = "unit-session",
                  own_run: bool = True) -> list[str]:
        """Send the step from a unit; return the List 2602 refusals.

        The peer of the request is this process. With own_run, its parent is the run's process, as for verify.sh.
        """
        run = request.run
        if isinstance(run, wire.RunIdentity) and run.pid != os.getpid():
            write_process(self.fixture.proc.path, run.pid, start=run.start_time)
            write_process(self.fixture.proc.path, os.getpid(), parent=run.pid if own_run else 1, name="python3")
        case = ServiceCase(self.fixture)
        case.role_for(named_machines.NotProducer("the unit verify", mac_job=mac_job, session_id=session))
        # These steps keep the configuration out of the test: the queue's reading is empty.
        # Each call is a new ask: a repeat send of the same bytes passes as the first send did (bob 22:29, K2).
        with mock.patch.object(build_targets, "current_fixed_eligibility", return_value={}):
            return named_refusals(case.replies(replace(readable(request, self.fixture.root), episode=uuid.uuid4().hex)))

    def lint_request(self, command: tuple[str, ...] = ("cargo", "clippy", "--workspace")) -> wire.PlacementRequest:
        request = placement_request(self.fixture)
        return replace(request, constraints=replace(request.constraints, command_kind="lint", command=command))

    def finish_on_mac(self, request: wire.PlacementRequest, status: int) -> None:
        """Run the step on the Mac through the queue, and report its exit status."""
        authorized = authorize_mac(self.fixture, request)
        _ = self.fixture.server.handle_request(wire.ExecutionReport("done", authorized.assignment, authorized.claim,
            execution_identity.ExecutionEvidenceUnavailable("the command has ended", self.fixture.clock.now()),
            placement.AttemptCompleted(status), placement.DispatchPathSettled()))

    def later_step(self, first: wire.PlacementRequest, fact: wire.StepFactWord) -> wire.PlacementRequest:
        """A later step of the same run that needs the fact."""
        return needs(replace(placement_request(self.fixture), run=first.run), fact)

    def test_a_hand_needs_macos_is_refused_with_one_line(self) -> None:
        self.assertEqual(self.unit_step(needs(placement_request(self.fixture), "macos")),
                         [MAC_FACT_REFUSAL])

    def test_a_mac_command_proves_macos_only_in_a_mac_job_of_the_code(self) -> None:
        request = placement_request(self.fixture)
        request = needs(replace(request, constraints=replace(request.constraints, command_kind="run")), "macos")
        self.assertEqual(self.unit_step(request, mac_job=True), [])
        self.assertEqual(self.unit_step(request), [MAC_FACT_REFUSAL], "the kind alone is the caller's claim")

    def test_a_lint_step_that_failed_on_the_mac_proves_macos_for_the_run(self) -> None:
        first = self.lint_request()
        self.finish_on_mac(first, 1)
        self.assertEqual(self.unit_step(self.later_step(first, "macos")), [])
        other = replace(self.later_step(first, "macos"), run=wire.RunIdentity(first.owner.pid + 1, "other"))
        self.assertEqual(self.unit_step(other), [MAC_FACT_REFUSAL], "another run has no proof")

    def test_a_natedev_hold_on_the_caller_proves_macos(self) -> None:
        request = needs(self.lint_request(), "macos")
        holders = self.fixture.root / "holders"
        holders.mkdir(parents=True, exist_ok=True)
        _ = (holders / "other").write_text("test hold\n")
        # The peer of the request is this process; the hold proof reads its start time.
        write_process(self.fixture.proc.path, os.getpid(), parent=1, name="python3")
        self.assertEqual(self.unit_step(request), [])
        self.assertEqual(self.unit_step(needs(placement_request(self.fixture), "macos")),
                         [MAC_FACT_REFUSAL], "a hold proves macos only for a lint step")
        # The command words decide a lint step; the kind is the caller's claim (bob 17:00, E1 blocker 2).
        self.assertEqual(self.unit_step(needs(self.lint_request(("cargo", "build")), "macos")),
                         [MAC_FACT_REFUSAL], "kind lint with another command")
        self.assertEqual(self.unit_step(request, session=""), [MAC_FACT_REFUSAL], "a caller with no staff session")
        from scripts.build_hold import build_hold
        with mock.patch.object(build_hold, "process_start_time", return_value=""):
            self.assertEqual(self.unit_step(request), [MAC_FACT_REFUSAL], "a gone peer")
        (holders / "other").unlink()
        self.assertEqual(self.unit_step(request), [MAC_FACT_REFUSAL], "the hold ended")

    def test_a_step_of_another_run_proves_nothing_for_this_caller(self) -> None:
        # The run identity is a field the caller sends; the run's process must be on the caller's chain (bob 15:01, point 5).
        first = self.lint_request()
        self.finish_on_mac(first, 1)
        self.assertEqual(self.unit_step(self.later_step(first, "macos"), own_run=False), [MAC_FACT_REFUSAL])
        self.assertEqual(self.unit_step(self.later_step(first, "macos")), [])

    def test_a_lint_kind_with_other_command_words_is_not_a_lint_step(self) -> None:
        # The command words decide a lint step; the kind is the caller's claim (bob 15:01, point 5).
        first = self.lint_request(("cargo", "build"))
        self.finish_on_mac(first, 1)
        self.assertEqual(self.unit_step(self.later_step(first, "macos")), [MAC_FACT_REFUSAL])

    def test_a_lint_step_that_passed_on_the_mac_proves_nothing(self) -> None:
        first = self.lint_request()
        self.finish_on_mac(first, 0)
        self.assertEqual(self.unit_step(self.later_step(first, "macos")), [MAC_FACT_REFUSAL])

    def test_linux_only_needs_no_proof(self) -> None:
        # linux-only names no machine: any free Linux machine runs the step (L2602 part a, bob 11:22).
        self.assertEqual(self.unit_step(needs(placement_request(self.fixture), "linux-only")), [])

    def test_the_proof_survives_a_service_restart(self) -> None:
        first = self.lint_request()
        self.finish_on_mac(first, 1)
        self.fixture.restart()
        self.assertEqual(self.unit_step(self.later_step(first, "macos")), [])

    def test_a_producer_permission_for_the_mac_allows_macos(self) -> None:
        case = ServiceCase(self.fixture)
        showrunner = staff_row("showrunner", "builds", SHOWRUNNER_SESSION)
        self.fixture.member_row = lambda reference: showrunner if reference == "builds" else None
        case.role_for(named_machines.ProducerCaller("bob"))
        peer, other = socket.socketpair()
        with peer, other:
            _ = self.fixture.server.handle_request(wire.MachinePermissionRequest(
                "r", "builds", "mac", self.fixture.clock.now() + 600, "Mac proof"), service.Connection(peer))
        case.role_for(named_machines.NotProducer("the showrunner builds", str(showrunner.id)))
        with redirect_stderr(io.StringIO()):
            self.assertEqual(named_refusals(case.replies(needs(placement_request(self.fixture), "macos"))), [])


class RealReadingTests(unittest.TestCase):
    """List 2602 (bob 22:29, K1 to K3): the rule reads the queue's own configuration files, with no mock of the reading."""

    @cached_property
    def fixture(self) -> PlacementFixture:
        return self.enterContext(PlacementFixture())

    @cached_property
    def repository(self) -> Path:
        return self.fixture.root / "hana"

    @cached_property
    def case(self) -> ServiceCase:
        case = ServiceCase(self.fixture)
        case.role_for(named_machines.NotProducer("the unit verify"))
        # The queue builds the candidates from its own configuration files (List 2760).
        self.fixture.step_candidates = self.counted
        return case

    @cached_property
    def builds(self) -> list[str]:
        return []

    def counted(self, request: wire.PlacementRequest, pin: str) -> tuple[placement.PlacementCandidate, ...] | str:
        self.builds.append(pin)
        configured = cast(service.StepCandidates, getattr(service, "_configured_candidates"))
        return configured(request, pin)

    @cached_property
    def checkouts(self) -> mock.MagicMock:
        return self.enterContext(mock.patch.object(build_folders, "verified_main_checkouts",
                                                   return_value={"hana": self.repository}))

    @override
    def setUp(self) -> None:
        root = self.fixture.root
        (self.repository / "crates" / "portable").mkdir(parents=True)
        _ = (self.repository / "Cargo.toml").write_text('[workspace]\nmembers=["crates/*"]\n')
        _ = (self.repository / "crates" / "portable" / "Cargo.toml").write_text(
            '[package]\nname="portable"\nversion="0.1.0"\n')
        _ = write_config_fixture(root / "build_targets.conf",
            "targets=mac,natedev\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\nenabled.mac=on\n"
            + "kind.natedev=local\nplatform.natedev=linux\n" + UNREACHABLE_WAIT_FIXTURE)
        self.mac_on()
        _ = self.enterContext(mock.patch.object(eligibility, "repository_identity",
                                                return_value=eligibility.KnownRepository("hana")))
        _ = self.enterContext(mock.patch.object(claim_state, "mac_repository_identity", return_value=fixture_mac_mirror(
            self.repository, "hana", "https://fixture.invalid/hana")))
        _ = self.enterContext(mock.patch.object(named_machines, "local_machine", return_value="natedev"))
        # The repository is a configured repository: a local claim reads only configured repositories (bob 00:54, point 1).
        _ = self.enterContext(mock.patch.object(build_folders, "repo_word", return_value="hana"))
        _ = self.checkouts

    def mac_on(self) -> None:
        _ = write_config_fixture(self.fixture.root / "mac_test.conf", "offload_exclude.hana=doc\n", template="mac_test")

    def mac_off(self) -> None:
        _ = write_config_fixture(self.fixture.root / "mac_test.conf", "offload_exclude.hana=test\n", template="mac_test")

    def step(self, *, local: bool = False) -> wire.PlacementRequest:
        """A test step as place-step builds it, with the configuration read at the ask."""
        request = placement_request(self.fixture)
        constraints = build_targets.fixed_placement_constraints(self.repository, "", "test", ("cargo", "nextest", "run"),
            request.constraints.session, "source-a")
        route = target_config.LocalRequired("offload_exclude") if local else target_config.ANY_ELIGIBLE_TARGET
        return replace(request, constraints=constraints, route=route)

    def only(self, request: wire.PlacementRequest, target: str) -> wire.PlacementRequest:
        candidates = tuple(item for item in request.constraints.candidates if item.destination.target == target)
        return replace(request, constraints=replace(request.constraints, candidates=candidates))

    def refusals(self, request: wire.PlacementRequest) -> list[str]:
        return named_refusals(self.case.replies(request))

    def lint_step_with_a_natedev_permission(self) -> tuple[wire.PlacementRequest, str]:
        """A lint step whose run holds proof of the macos fact and can take a natedev permission; and the permission's key."""
        fixture, server = self.fixture, self.fixture.server
        permission = wire.MachinePermission("builds-id", "builds", "bob", "natedev", "proof", fixture.clock.now() + 3600)
        key = service.permission_key("builds-id", "natedev")
        server.machine_permissions[key] = permission
        self.case.role_for(named_machines.NotProducer("the showrunner builds", "builds-id"))
        step = self.step()
        run = step.run
        assert isinstance(run, wire.RunIdentity)
        # An earlier lint step of the run failed on the Mac. This proves the macos fact.
        write_process(fixture.proc.path, run.pid, start=run.start_time)
        write_process(fixture.proc.path, os.getpid(), parent=run.pid, name="python3")
        server.run_steps[admission_records.run_owner(run.pid, run.start_time)] = wire.RunSteps(
            run, (wire.StepResult("lint", "mac", True, 1),))
        return replace(step, constraints=replace(step.constraints, command_kind="lint",
                                                 command=("cargo", "clippy", "--workspace"))), key

    def test_a_macos_step_keeps_the_mac_and_leaves_a_natedev_permission_unused(self) -> None:
        fixture, server = self.fixture, self.fixture.server
        lint, key = self.lint_step_with_a_natedev_permission()
        permission = server.machine_permissions[key]
        self.assertIsInstance(lint.local, wire.LocalAdmissionContext)
        macos = needs(lint, "macos")
        # Memory is free on natedev, so a natedev place would start at once.
        fixture.free(60 * GIB)
        write_pressure_reading(fixture.readings.pressure_path)
        with redirect_stderr(io.StringIO()):
            reply, = self.case.replies(macos)
            _ = fixture.run_pass()
        self.assertFalse(server.reservations)
        self.assertIsInstance(reply, wire.PlacementWait)
        self.assertEqual(server.placement_requests[macos.episode].constraints.selection, placement.MacOnlyHost())
        self.assertEqual((server.machine_permissions, server.pinned_episodes), ({key: permission}, {}))
        # The next step with no macos fact gets the permission.
        later = replace(lint, episode=uuid.uuid4().hex)
        with redirect_stderr(io.StringIO()):
            _ = self.case.replies(later)
        self.assertEqual(server.placement_requests[later.episode].constraints.selection, placement.PinnedHost("natedev"))

    def test_a_macos_step_that_waits_with_a_natedev_pin_keeps_it_at_a_new_estimate(self) -> None:
        fixture, server = self.fixture, self.fixture.server
        lint, _ = self.lint_step_with_a_natedev_permission()
        fixture.free(0)
        first = needs(lint, "macos")
        # A service from before the macos rule gave this pin, and the state kept it.
        with redirect_stderr(io.StringIO()), mock.patch.object(named_machines, "offers_mac", return_value=False):
            _ = self.case.replies(first)
        self.assertEqual(server.placement_requests[first.episode].constraints.selection, placement.PinnedHost("natedev"))
        fixture.clock.advance(1)
        second = replace(first, profile=replace(first.profile, estimated_at=fixture.clock.now()))
        with redirect_stderr(io.StringIO()):
            _ = self.case.replies(second)
            fixture.free(60 * GIB)
            write_pressure_reading(fixture.readings.pressure_path)
            _ = fixture.run_pass()
        self.assertIn(first.episode, server.reservations, "the pinned step starts on natedev")

    def test_the_queue_reading_makes_the_candidates(self) -> None:
        # The caller's candidates leave out the Mac; the queue builds them from its own reading (List 2760).
        for mac_allowed in (True, False):
            with self.subTest(mac_allowed=mac_allowed):
                if mac_allowed:
                    self.mac_on()
                else:
                    self.mac_off()
                request = replace(self.only(self.step(), "natedev"), episode=uuid.uuid4().hex)
                self.assertEqual(self.refusals(request), [])
                saved = self.fixture.server.placement_requests[request.episode].constraints
                mac, = (candidate for candidate in saved.candidates if candidate.destination.target == "mac")
                self.assertEqual(isinstance(mac.eligibility, placement.AllowedHost), mac_allowed)
                self.assertEqual(saved.selection, placement.ConfiguredOrder())

    def assert_wrapper_step_stays_local(self, step: str, *argv: str) -> None:
        """The Bash wait of a wrapper cargo step, as queue_place builds it, gets only natedev (L5641, bob 03:13).

        The Mac is free and allowed for the repository, and the request is the check-once admit of the step.
        """
        self.mac_on()
        local = self.fixture.request()
        if not isinstance(local.profile, admission_records.StepProfile):
            self.fail("the fixture step has no step profile")
        local = replace(local, argv=("cargo", *argv), cwd=str(self.repository), profile=replace(local.profile, step=step))
        request = queue_place.local_placement_request(local, self.repository)
        self.assertEqual(self.refusals(request), [])
        saved = self.fixture.server.placement_requests[request.episode]
        self.assertEqual([candidate.destination.target for candidate in saved.constraints.candidates], ["natedev"])
        # No new wait text: the step shows the route that an AdmitRequest shows.
        self.assertEqual(saved.route, admission_records.DIRECT_CARGO)

    def test_a_wrapper_build_step_never_gets_the_mac(self) -> None:
        self.assert_wrapper_step_stays_local("build", "build")

    def test_a_wrapper_test_step_never_gets_the_mac(self) -> None:
        self.assert_wrapper_step_stays_local("nextest", "nextest", "run")

    def test_a_wrapper_install_never_gets_the_mac(self) -> None:
        self.assert_wrapper_step_stays_local("install", "install", "--path", ".")

    def test_a_hand_made_run_that_only_natedev_can_take_never_gets_the_mac(self) -> None:
        # The Mac is free and allowed, but hand_made found that it cannot take the run; the queue keeps natedev (L5798).
        from scripts.production import hand_made

        self.mac_on()
        reason = "the first word /nix/store/fixture/bin/node is in no Mac program folder"
        request = hand_made.placement_request(hand_made.Request(
            "trial", ("natedev",), self.repository, ("node", "proof.mjs"), local_reason=reason), self.fixture.request())
        self.assertEqual(self.refusals(request), [])
        saved = self.fixture.server.placement_requests[request.episode]
        self.assertEqual(saved.route, target_config.LocalRequired(reason))
        self.assertEqual({candidate.destination.target: candidate.eligibility for candidate in saved.constraints.candidates},
                         {"mac": placement.FixedExclusion(reason), "natedev": placement.AllowedHost()})

        server = self.fixture.server
        self.case.role_for(named_machines.NotProducer("the showrunner builds", "builds-id"))
        # Use the real local target lookup so a missing remote settings file affects the route.
        _ = self.enterContext(mock.patch.object(named_machines, "local_machine", local_machine))
        registry = self.fixture.root / "build_targets.conf"
        for machine, missing in (("mac", False), ("natedev", False), ("natedev", True), ("mac-linux", False)):
            with self.subTest(machine=machine, missing=missing):
                if missing:
                    _ = write_config_fixture(registry, "settings.mac=missing.conf\n")
                if machine == "mac-linux":
                    _ = mac_linux_fixture(self.fixture)
                    _ = write_config_fixture(registry, "lanes.mac-linux.claude_commands=1\n")
                    lane = target_config.enabled_lane_limit(target_config.read_registry(), machine, "claude_commands")
                    self.assertEqual(lane, target_config.CappedLane(1))
                permission = wire.MachinePermission("builds-id", "builds", "bob", machine, "proof",
                                                    self.fixture.clock.now() + 3600)
                key = service.permission_key("builds-id", machine)
                server.machine_permissions = {key: permission}
                asked = replace(request, episode=uuid.uuid4().hex)
                self.assertEqual(self.refusals(asked), [])
                kept = server.placement_requests[asked.episode]
                if machine == "mac":
                    self.assertEqual((kept.route, kept.constraints), (saved.route, saved.constraints))
                    self.assertNotIn(asked.episode, server.pinned_episodes)
                    self.assertEqual(server.machine_permissions.pop(key), permission)
                else:
                    self.assertEqual(kept.constraints.selection, placement.PinnedHost(machine))
                    if missing:
                        self.assertEqual(kept.route, target_config.PinnedTarget(machine))

    def test_a_step_the_queue_cannot_read_is_refused(self) -> None:
        request = self.step()
        unreadable = REFUSAL_HEAD + "The queue cannot read this step's configuration: {}, and the caller is the unit verify."
        cases = {
            "a relative repository": ("test", "hana", "its repository path is not absolute"),
            "a missing repository": ("test", str(self.repository / "gone"), "its repository is not a folder"),
        }
        for label, (kind, repository, why) in cases.items():
            with self.subTest(label):
                changed = replace(request, constraints=replace(request.constraints, command_kind=kind, repository=repository))
                self.assertEqual(self.refusals(changed), [unreadable.format(why)])

    def test_a_selection_or_a_settings_file_of_the_caller_is_not_read(self) -> None:
        request = self.step()
        mac, = (item for item in request.constraints.candidates if item.destination.target == "mac")
        other = replace(mac, settings=placement.ExplicitProviderSettings(self.fixture.root / "other.conf"))
        cases: dict[str, placement.PlacementConstraints] = {
            "a pin selection (offload.py --target)": replace(request.constraints, selection=placement.PinnedHost("mac")),
            "a Mac-only selection": replace(request.constraints, selection=placement.MacOnlyHost()),
            "a candidate with the caller's settings file": replace(request.constraints, candidates=tuple(
                other if item == mac else item for item in request.constraints.candidates)),
        }
        for label, constraints in cases.items():
            with self.subTest(label):
                changed = replace(request, episode=uuid.uuid4().hex, constraints=constraints)
                self.assertEqual(self.refusals(changed), [])
                saved = self.fixture.server.placement_requests[changed.episode].constraints
                self.assertEqual((saved.candidates, saved.selection), (request.constraints.candidates, placement.ConfiguredOrder()))

    def test_a_repeat_send_is_not_refused_after_a_machine_switches_on(self) -> None:
        # K2: the first send passed while the Mac was excluded; the Mac then switches on.
        self.mac_off()
        request = self.step(local=True)
        self.assertEqual(self.refusals(request), [])
        self.assertIn(request.episode, self.fixture.server.placement_requests)
        self.mac_on()
        # K1: the repeat send of the same bytes reads the configuration no more.
        self.builds.clear()
        self.assertEqual(self.refusals(request), [])
        self.assertEqual(self.builds, [])
        # Changed bytes are a new ask: the queue builds the candidates again. Its local route asks for nothing (List 2760).
        changed = replace(request, constraints=replace(request.constraints, command=("cargo", "nextest", "run", "-p", "portable")))
        self.assertEqual(self.refusals(changed), [])
        self.assertEqual(self.builds, [""])

    def test_a_repeat_send_after_a_service_restart_reads_the_configuration_no_more(self) -> None:
        # bob 00:54, point 3: the service saves the digest of the first send, so a reload keeps the check.
        self.mac_off()
        request = self.step(local=True)
        self.assertEqual(self.refusals(request), [])
        self.fixture.restart()
        self.assertEqual(self.fixture.server.placement_request_digests.get(request.episode),
                         hashlib.sha256(wire.encode_request(request).encode()).hexdigest())
        self.mac_on()
        with mock.patch.object(build_targets, "current_fixed_eligibility", wraps=build_targets.current_fixed_eligibility) as read:
            self.assertEqual(self.refusals(request), [])
            self.assertEqual(read.call_count, 0)

    def test_an_empty_or_failed_reading_with_a_local_route_names_no_machine(self) -> None:
        # bob 00:54, point 4: a reading with no machine, or a failed read of the queue's files, keeps no step on natedev.
        # The queue builds the route from the fields, so the caller's local route asks for nothing (List 2760).
        readings: dict[str, dict[str, placement.HostEligibility]] = {
            "an empty reading": {},
            "an unreadable Mac state": {"natedev": placement.AllowedHost(), "mac": placement.FixedExclusion("state unreadable")},
            "unreadable guest settings": {"natedev": placement.AllowedHost(),
                                          "mac": placement.FixedExclusion("mac_linux_settings_unreadable")},
        }
        for label, reading in readings.items():
            with self.subTest(label), mock.patch.object(build_targets, "current_fixed_eligibility", return_value=reading):
                self.assertEqual(self.refusals(self.step(local=True)), [])

    def test_a_mac_copy_of_a_live_test_step_of_the_own_run_is_the_code_choice(self) -> None:
        parent = self.step()
        run = parent.run
        assert isinstance(run, wire.RunIdentity)
        write_process(self.fixture.proc.path, run.pid, start=run.start_time)
        write_process(self.fixture.proc.path, os.getpid(), parent=run.pid, name="python3")
        parent = replace(parent, constraints=replace(parent.constraints,
                         command=("cargo", "nextest", "run", "--profile", "ci", "-p", "portable")))
        self.assertEqual(self.refusals(parent), [])
        # copy_watch.py runs the parent's nextest words on the Mac, with the parent's profile left out.
        copy = replace(placement_request(self.fixture), run=run, purpose=placement.SpeculativeCopy(parent.episode, 0.0),
                       constraints=replace(self.only(parent, "mac").constraints, selection=placement.PinnedHost("mac"),
                                           command=("cargo", "nextest", "run", "-p", "portable")))
        unproved = [named_machines.COPY_REFUSAL]

        def command(*words: str) -> wire.PlacementRequest:
            return replace(copy, constraints=replace(copy.constraints, command=words))

        cases: dict[str, tuple[wire.PlacementRequest, list[str]]] = {
            "the copy of the own step": (copy, []),
            # The queue makes the pin, so the caller's selection names no machine (List 2760).
            "a copy with another selection": (
                replace(copy, constraints=replace(copy.constraints, selection=placement.PinnedHost("natedev"))), []),
            "a copy of another run": (replace(copy, run=wire.RunIdentity(run.pid + 1, run.start_time)), unproved),
            "a copy that runs another command": (command("cargo", "build"), unproved),
            "a copy that runs other tests": (command("cargo", "nextest", "run", "-p", "other"), unproved),
            "a copy with no test words": (command("cargo", "nextest", "run"), unproved),
            "a copy of no live step": (replace(copy, purpose=placement.SpeculativeCopy("gone", 0.0)), unproved),
        }
        for label, (request, expected) in cases.items():
            with self.subTest(label):
                sent = replace(request, episode=uuid.uuid4().hex)
                self.assertEqual(self.refusals(sent), expected)
                if not expected:
                    saved = self.fixture.server.placement_requests[sent.episode].constraints
                    self.assertEqual(saved.selection, placement.PinnedHost("mac"))
                    self.assertEqual({item.destination.target for item in saved.candidates if item.destination.provider == "local"}, set())


class CommandWritesTreeTests(unittest.TestCase):
    def test_the_rule_matches_step_writes_tree_in_verify_sh(self) -> None:
        cases = {
            ("cargo", "fmt"): True,
            ("cargo", "+nightly", "fmt", "--all"): True,
            ("env", "-u", "RUSTFLAGS", "A=1", "cargo", "clippy", "--fix", "--allow-dirty"): True,
            ("cargo", "mend", "--fix"): True,
            ("cargo", "clippy", "--", "--fix"): False,
            ("cargo", "clippy"): False,
            ("cargo", "build"): False,
            ("make", "fmt"): False,
        }
        for command, writes in cases.items():
            with self.subTest(" ".join(command)):
                self.assertEqual(target_config.command_writes_tree(command), writes)

    def test_a_lint_step_is_read_from_its_command_words(self) -> None:
        # bob 17:00, E1 blocker 2: the kind is the caller's claim; the words decide a lint step.
        cases = {
            ("cargo", "clippy", "--workspace"): True,
            ("env", "A=1", "cargo", "+nightly", "mend", "--all-targets"): True,
            ("cargo", "clippy", "--fix"): False,
            ("cargo", "build"): False,
            ("bash", "-c", "cargo clippy"): False,
        }
        for command, lint in cases.items():
            with self.subTest(" ".join(command)):
                self.assertEqual(target_config.command_is_lint(command), lint)


class MachinePermissionTests(unittest.TestCase):
    """List 2602: a producer pins the next run of one staff member to one machine; the run passes no flag."""

    showrunner: staff.StaffRow = staff_row("showrunner", "builds", SHOWRUNNER_SESSION)

    @cached_property
    def case(self) -> ServiceCase:
        case = ServiceCase(self.enterContext(PlacementFixture()))
        case.fixture.member_row = lambda reference: self.showrunner if reference == "builds" else None
        # The steps ask for no machine: the queue's configuration reading is empty.
        _ = self.enterContext(mock.patch.object(build_targets, "current_fixed_eligibility", return_value={}))
        return case

    def allow(self, member: str = "builds", machine: str = "mac", minutes: float = 60,
              words: str = "Mac proof for List 2602") -> list[wire.Reply]:
        self.case.role_for(named_machines.ProducerCaller("bob"))
        peer, other = socket.socketpair()
        with peer, other:
            return self.case.fixture.server.handle_request(wire.MachinePermissionRequest(
                uuid.uuid4().hex, member, machine, self.case.fixture.clock.now() + minutes * 60, words),
                service.Connection(peer))

    def as_showrunner(self) -> None:
        self.case.role_for(named_machines.NotProducer("the showrunner builds", str(self.showrunner.id)))

    def step(self, run: wire.RunIdentity | wire.NoRun | None = None, *, assign: bool = False
             ) -> tuple[wire.PlacementRequest, str]:
        """Send one step with no machine in it; return the request and the service's log.

        With assign, the step gets its assignment, which takes a permission that pinned it (section 4c).
        """
        request = self.case.request(names=None)
        request = request if run is None else replace(request, run=run)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(named_refusals(self.case.replies(request)), [])
            if assign:
                fixture = cast(PlacementFixture, self.case.fixture)
                _ = publish_candidate(fixture, fixture.server.placement_requests[request.episode])
                reply, = self.case.replies(request)
                self.assertIsInstance(reply, wire.Assignment, reply)
        return request, stderr.getvalue()

    def test_the_permission_pins_the_next_run_and_its_later_steps(self) -> None:
        until = self.case.fixture.clock.now() + 3600
        self.assertEqual(self.allow(), [wire.MachinePermissionGranted("builds", "mac", until)])
        self.as_showrunner()
        first, written = self.step(assign=True)
        self.assertIn("producer bob pinned this run of builds to mac: Mac proof for List 2602", written)
        permission = self.case.fixture.server.machine_permissions[service.permission_key(str(self.showrunner.id), "mac")]
        self.assertEqual(permission.run, first.run, "the first step binds the run")
        self.assertEqual(named_machines.permission_route(permission), target_config.PinnedTarget("mac"))
        _ = self.step(first.run)
        self.assertIn(service.permission_key(str(self.showrunner.id), "mac"), self.case.fixture.server.machine_permissions, "a later step of the same run")
        _, written = self.step(wire.RunIdentity(first.owner.pid + 1, first.owner.start_time))
        self.assertNotIn("pinned", written, "another run of the member is not pinned while the first lives")

    def test_the_permission_pins_a_detached_run_of_a_showrunner_with_no_open_run(self) -> None:
        _ = self.allow()
        chain = private_chain(self)
        showrunner = str(self.showrunner.id)
        chain.detached(showrunner, folder=unit_runs.staff_run_folder(showrunner))
        self.case.role_for(chain.role_from(TOOL_PID, OWNERS.get))
        _, written = self.step(assign=True)
        self.assertIn("producer bob pinned this run of builds to mac: Mac proof for List 2602", written)

    def outside_run(self, pid: int | None = None) -> wire.PlacementRequest:
        """A step outside a run, like the Mac cargo-liner install of mac_queue_run.py; its owner is the runner process."""
        request = replace(self.case.request(names=None), run=wire.NO_RUN, episode=uuid.uuid4().hex)
        return request if pid is None else replace(request, owner=replace(request.owner, pid=pid))

    def send(self, request: wire.PlacementRequest) -> str:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(named_refusals(self.case.replies(request)), [])
        return stderr.getvalue()

    def take_outside_run(self) -> tuple[wire.PlacementRequest, str]:
        """Grant the Mac to builds, then a step outside a run takes it at its assignment."""
        _ = self.allow()
        self.as_showrunner()
        first = self.outside_run()
        _ = self.send(first)
        fixture = cast(PlacementFixture, self.case.fixture)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            _ = publish_candidate(fixture, fixture.server.placement_requests[first.episode])
            reply, = self.case.replies(first)
        self.assertIsInstance(reply, wire.Assignment, reply)
        self.assertIn("producer bob pinned this run of builds to mac", stderr.getvalue())
        key = service.permission_key(str(self.showrunner.id), "mac")
        self.assertEqual(fixture.server.machine_permissions[key].run,
                         wire.RunIdentity(first.owner.pid, first.owner.start_time), "the runner process holds it")
        return first, key

    def test_a_busy_mac_retry_of_the_same_runner_outside_a_run_stays_pinned(self) -> None:
        # bob 05:08 +07 Dec 17: the Mac install lost its permission when the busy Mac made it send again.
        first, key = self.take_outside_run()
        server = self.case.fixture.server
        # A busy Mac closes the attempt, and the queue forgets the episode's request (admission_service.py, ended episodes).
        _ = server.placement_requests.pop(first.episode)
        _ = server.placement_request_digests.pop(first.episode, None)
        _ = server.current_assignments.pop(first.episode, None)
        server.assignments = {name: saved for name, saved in server.assignments.items()
                              if saved.assignment.episode != first.episode}
        _ = self.send(first)
        self.assertEqual(server.placement_requests[first.episode].constraints.selection, placement.PinnedHost("mac"))
        self.assertIn(key, server.machine_permissions)

    def test_after_the_runner_outside_a_run_ends_a_new_step_finds_no_permission(self) -> None:
        first, key = self.take_outside_run()
        server = self.case.fixture.server
        later = self.outside_run(first.owner.pid + 1)
        # The new runner is live; the first runner has ended.
        with (mock.patch.object(server, "_live", return_value=True),
              mock.patch.object(server, "_run_alive", return_value=False)):
            written = self.send(later)
        self.assertNotIn("pinned", written)
        self.assertNotEqual(server.placement_requests[later.episode].constraints.selection, placement.PinnedHost("mac"))
        self.assertNotIn(key, server.machine_permissions, "the ended runner's permission ends")

    def test_a_second_command_of_the_session_in_a_new_process_finds_no_permission(self) -> None:
        first, key = self.take_outside_run()
        server = self.case.fixture.server
        second = self.outside_run(first.owner.pid + 1)
        with mock.patch.object(server, "_live", return_value=True):
            written = self.send(second)
        self.assertNotIn("pinned", written)
        self.assertNotEqual(server.placement_requests[second.episode].constraints.selection, placement.PinnedHost("mac"))
        self.assertEqual(server.machine_permissions[key].run, wire.RunIdentity(first.owner.pid, first.owner.start_time),
                         "one permission serves one command")

    def test_a_tree_write_of_a_member_with_a_permission_stays_on_natedev(self) -> None:
        # The caller is a showrunner, not a producer: the rule reads its permission (bob 16:14, E1 blocker 3).
        _ = self.allow()
        self.as_showrunner()
        fmt = self.case.request(names=None, facts=("tree-write",), command=("cargo", "fmt"))
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(named_refusals(self.case.replies(fmt)), [])
        self.assertNotIn("pinned", stderr.getvalue())
        permission = self.case.fixture.server.machine_permissions[service.permission_key(str(self.showrunner.id), "mac")]
        self.assertNotIsInstance(permission.run, wire.RunIdentity, "a tree write takes no permission")

    def test_a_local_admission_takes_no_permission(self) -> None:
        _ = self.allow()
        self.as_showrunner()
        peer, other = socket.socketpair()
        with peer, other, redirect_stderr(io.StringIO()), self.case.fixture.server.silent_replies():
            _ = self.case.fixture.server.handle_request(self.case.fixture.request(), service.Connection(peer))
        self.assertIn(service.permission_key(str(self.showrunner.id), "mac"), self.case.fixture.server.machine_permissions,
                      "an admission with no run identity leaves the permission for the run")

    def test_a_gate_leaves_an_open_mac_lane_for_the_next_step(self) -> None:
        from scripts.build_queue.admission_jobs import StepJob
        from scripts.build_targets import gate_targets

        self.private_builds_page()
        fixture = cast(PlacementFixture, self.case.fixture)
        _ = self.producer_messages
        _ = write_config_fixture(fixture.root / "build_targets.conf",
            "targets=mac,natedev\nenabled.mac=on\nlanes.mac.claude_commands=1\nlanes.natedev.claude_commands=1\n")
        _ = self.enterContext(mock.patch.object(gate_targets, "is_claude_gate_source", return_value=True))
        mirror = fixture_mac_mirror(fixture.root, "claude_commands", "https://fixture.invalid/claude_commands")
        _ = self.enterContext(mock.patch.object(claim_state, "mac_repository_identity", return_value=mirror))
        fixture.server.gate_request = gate_targets.queue_gate_request
        gate = self.case.request(names=("natedev",), command=("scripts/lib/py", "scripts/production/gate.py", "--affected"))
        gate = replace(gate, profile=replace(gate.profile, step="test-affected", repo="claude_commands"),
            identity=replace(gate.identity, step="test-affected", job=StepJob("test-affected")),
            constraints=replace(gate.constraints, command_kind="final", package="", candidates=(local_candidate(fixture),)))
        fixture.free(GIB)
        self.as_showrunner()
        earlier = self.case.request()
        plain = replace(gate, episode=earlier.episode, since=gate.since - 1, owner=earlier.owner, run=earlier.run)
        _ = self.send(plain)
        expected = fixture.server.placement_requests[plain.episode]
        _ = self.allow()
        self.as_showrunner()
        key = service.permission_key(str(self.showrunner.id), "mac")
        permission = fixture.server.machine_permissions[key]
        pinned = named_machines.pinned_request(fixture.server.permitted_candidates(expected, permission), permission)
        assert isinstance(pinned, wire.PlacementRequest), pinned
        mac, = pinned.constraints.candidates
        self.assertEqual(mac.destination.scope, claim_state.RepositoryScope("claude_commands", mirror.key))
        lane = target_config.enabled_lane_limit(target_config.read_registry(), mac.destination.target, "claude_commands")
        self.assertEqual(lane, target_config.CappedLane(1))

        def send_gate() -> str:
            _ = self.send(gate)
            kept = fixture.server.placement_requests[gate.episode]
            self.assertEqual(kept.constraints.selection, expected.constraints.selection, f"Mac lane {lane}")
            self.assertEqual(kept.constraints.candidates, expected.constraints.candidates)
            self.assertEqual(kept.route, expected.route)
            self.assertNotIn(gate.episode, fixture.server.pinned_episodes)
            permission = fixture.server.machine_permissions[key]
            self.assertEqual((permission.pinned, permission.run, permission.without_place), (wire.NO_RUN, wire.NO_RUN, ()))
            for text in self.wait_texts(gate):
                self.assertNotIn(placement.MAC_PERMISSION_WITHOUT_PLACE, text)
            self.assert_no_message()
            published = fixture.server.published
            assert isinstance(published, service.PublishedReplies)
            first, second = (published.wait_positions[admission_records.run_owner(owner.pid, owner.start_time)]
                             for owner in (plain.owner, gate.owner))
            self.assertEqual(second, first + 1)
            return next(place.move_id for place in fixture.server.places.values() if place.episode == gate.episode)

        place = send_gate()
        fixture.restart()
        fixture.server.gate_request = gate_targets.queue_gate_request
        self.assertEqual(send_gate(), place)
        # Restore the pin that an older queue gave this waiting gate.
        server = fixture.server
        permission = server.machine_permissions[key]
        server.placement_requests[gate.episode] = replace(server.placement_requests[gate.episode],
            route=pinned.route, constraints=pinned.constraints)
        server.pinned_episodes[gate.episode] = key
        server.machine_permissions[key] = replace(permission, pinned=gate.run)
        server.persist()
        fixture.restart()
        fixture.server.gate_request = gate_targets.queue_gate_request
        self.assertEqual(send_gate(), place)
        step, _ = self.step(assign=True)
        self.assertEqual(fixture.server.machine_permissions[key].run, step.run)

    def test_a_gate_or_hand_command_goes_elsewhere_while_the_permitted_machine_is_closed(self) -> None:
        # List 2754: a gate of verify waited without end for natedev, whose claude_commands lane is 0.
        fixture = cast(PlacementFixture, self.case.fixture)
        _ = mac_linux_fixture(fixture)
        registry, server = fixture.root / "build_targets.conf", fixture.server
        both = (mac_linux_candidate(), local_candidate(fixture))
        gate, step = self.case.request(), self.case.request(names=None)
        hand_made = replace(step, constraints=replace(step.constraints, command_kind=placement.HAND_MADE_KIND))
        lane, switch = "lanes.natedev.claude_commands", "enabled.mac-linux"
        # A run that is in line at a grant does not take it, so each send is a new run.
        runs = (wire.RunIdentity(step.owner.pid + offset, step.owner.start_time) for offset in itertools.count(1))
        for name, kind, machine, closed, opened in (
                ("a gate and a lane of 0", gate, "natedev", f"{lane}=0\n", f"{lane}=1\n"),
                ("a gate and a machine that is off", gate, "mac-linux", f"{switch}=off\n", f"{switch}=on\n"),
                ("a hand command", hand_made, "mac-linux", f"{switch}=off\n", f"{switch}=on\n")):
            with self.subTest(name):
                _ = write_config_fixture(registry, f"{lane}=1\nlanes.mac-linux.claude_commands=1\n")
                asked = self.permitted_ask(kind, both, machine, next(runs))
                key = service.permission_key(str(self.showrunner.id), machine)
                _ = write_config_fixture(registry, closed)
                _ = self.send(asked)
                sent = server.placement_requests[asked.episode].constraints
                self.assertEqual((sent.candidates, sent.selection), (both, asked.constraints.selection))
                self.assertNotIn(asked.episode, server.pinned_episodes)
                self.assertEqual((server.machine_permissions[key].pinned, server.machine_permissions[key].run),
                                 (wire.NO_RUN, wire.NO_RUN), "the permission stays for the next run")
                _ = write_config_fixture(registry, opened)
                later = replace(asked, episode=uuid.uuid4().hex, run=next(runs))
                _ = self.send(later)
                self.assertEqual(server.placement_requests[later.episode].constraints.selection, placement.PinnedHost(machine))
                permission = server.machine_permissions.pop(key)
                self.assertIn(later.run, (permission.pinned, permission.run), "the next run that fits gets the permission")
        with self.subTest("a verify step keeps the machine that verify.sh reads"):
            asked = self.permitted_ask(step, both, "mac-linux", next(runs))
            _ = write_config_fixture(registry, f"{switch}=off\n")
            _ = self.send(asked)
            self.assertIn(asked.episode, server.pinned_episodes)

    def test_a_waiting_gate_or_hand_command_leaves_a_permitted_machine_that_closes(self) -> None:
        # List 2754: a gate that already waited with a pin stayed in the line of the machine that closed.
        fixture = cast(PlacementFixture, self.case.fixture)
        _ = mac_linux_fixture(fixture)
        registry, server = fixture.root / "build_targets.conf", fixture.server
        both = (mac_linux_candidate(), local_candidate(fixture))
        gate, step = self.case.request(), self.case.request(names=None)
        hand_made = replace(step, constraints=replace(step.constraints, command_kind=placement.HAND_MADE_KIND))
        lane, switch = "lanes.natedev.claude_commands", "enabled.mac-linux"
        opened = f"{lane}=1\nlanes.mac-linux.claude_commands=1\n{switch}=on\n"
        runs = (wire.RunIdentity(step.owner.pid + offset, step.owner.start_time) for offset in itertools.count(1))

        def place_of(asked: wire.PlacementRequest) -> str:
            return next(place.move_id for place in server.places.values() if place.episode == asked.episode)

        def sent_pinned(kind: wire.PlacementRequest, machine: str) -> tuple[wire.PlacementRequest, str]:
            _ = write_config_fixture(registry, opened)
            server.machine_permissions.clear()
            run = next(runs)
            # Each run has its own arrival time, so each run has its own place.
            asked = replace(self.permitted_ask(kind, both, machine, run), since=kind.since + run.pid - step.owner.pid)
            _ = self.send(asked)
            self.assertEqual(server.placement_requests[asked.episode].constraints.selection, placement.PinnedHost(machine))
            return asked, place_of(asked)

        with self.subTest("a run that has its place on the machine is not touched"):
            asked, _ = sent_pinned(gate, "natedev")
            self.assertIn(asked.episode, server.current_assignments)
            _ = write_config_fixture(registry, f"{lane}=0\n")
            _ = self.send(asked)
            self.assertEqual(server.placement_requests[asked.episode].constraints.selection, placement.PinnedHost("natedev"))
        # With another run active and little memory, a run for natedev waits.
        _ = fixture.readings.host_path.write_text(f"MemTotal: {60 * GIB // 1024} kB\nMemAvailable: {GIB // 1024} kB\n")
        for name, kind, machine, closed in (
                ("a gate and a lane of 0", gate, "natedev", f"{lane}=0\n"),
                ("a gate and a machine that is off", gate, "mac-linux", f"{switch}=off\n"),
                ("a hand command", hand_made, "mac-linux", f"{switch}=off\n")):
            with self.subTest(name):
                asked, place = sent_pinned(kind, machine)
                self.assertNotIn(asked.episode, server.current_assignments, "the run waits")
                key = service.permission_key(str(self.showrunner.id), machine)
                _ = write_config_fixture(registry, closed)
                _ = self.send(asked)
                kept = server.placement_requests[asked.episode]
                self.assertEqual((kept.constraints.candidates, kept.constraints.selection),
                                 (both, asked.constraints.selection))
                self.assertEqual(place_of(asked), place, "the run keeps its place")
                self.assertNotIn(asked.episode, server.pinned_episodes)
                self.assertEqual((server.machine_permissions[key].pinned, server.machine_permissions[key].run),
                                 (wire.NO_RUN, wire.NO_RUN), "the permission is free for the next run")
                reply, = self.case.replies(asked)
                self.assertIsInstance(reply, wire.PlacementWait, "the run still waits")
                self.assertEqual(server.placement_requests[asked.episode].constraints, kept.constraints)
                # The machine opens again, and the client sends a new estimate time.
                _ = write_config_fixture(registry, opened)
                _ = self.send(replace(asked, profile=replace(asked.profile, estimated_at=asked.profile.estimated_at + 1)))
                self.assertNotIn(asked.episode, server.pinned_episodes)
                self.assertEqual(server.machine_permissions[key].pinned, wire.NO_RUN, "the run takes no permission again")
        with self.subTest("the permission stays with a run while another request of the run has the pin"):
            asked, _ = sent_pinned(gate, "mac-linux")
            other = replace(asked, episode=uuid.uuid4().hex, since=asked.since + 0.5)
            _ = self.send(other)
            permission, = server.machine_permissions.values()
            self.assertEqual(permission.pinned, asked.run)
            _ = write_config_fixture(registry, f"{switch}=off\n")
            _ = self.send(asked)
            self.assertEqual(list(server.machine_permissions.values()), [permission])
            _ = self.send(other)
            permission, = server.machine_permissions.values()
            self.assertEqual(permission.pinned, wire.NO_RUN)
        with self.subTest("a verify step keeps the machine that verify.sh reads"):
            asked, _ = sent_pinned(step, "mac-linux")
            _ = write_config_fixture(registry, f"{switch}=off\n")
            _ = self.send(asked)
            self.assertIn(asked.episode, server.pinned_episodes)

    def childtrial_command(self, *, machine: str = "mac", gate: bool = False) -> wire.PlacementRequest:
        """A new hand command or gate of a repository with no Mac lane, for natedev or the Mac, after a permission (List 6427)."""
        fixture = self.case.fixture
        # With another run active and little memory, a run for natedev waits.
        _ = fixture.readings.host_path.write_text(f"MemTotal: {60 * GIB // 1024} kB\nMemAvailable: {GIB // 1024} kB\n")
        if machine:
            _ = self.allow(machine=machine, words="a proof of List 6427")
        self.as_showrunner()
        return self.next_childtrial_command(gate=gate)

    def next_childtrial_command(self, *, gate: bool = False) -> wire.PlacementRequest:
        fixture, number = self.case.fixture, next(self.childtrial_runs)
        step = readable(placement_request(fixture, scope=claim_state.RepositoryScope("childtrial")), fixture.root)
        step = replace(step, profile=replace(step.profile, repo="claude_commands"))
        mac = step.constraints.candidates[0]
        # The gate targets make a gate, and the command kind makes a hand command.
        identity = self.case.request().identity if gate else step.identity
        kind = step.constraints.command_kind if gate else placement.HAND_MADE_KIND
        return replace(step, identity=identity, episode=uuid.uuid4().hex, since=step.since + number,
                       run=wire.RunIdentity(step.owner.pid + number, step.owner.start_time),
                       constraints=replace(step.constraints, command_kind=kind,
                                           candidates=(local_candidate(fixture), mac)))

    @cached_property
    def childtrial_runs(self) -> Iterator[int]:
        return itertools.count(1)

    @cached_property
    def producer_messages(self) -> SimpleQueue[tuple[str, str]]:
        """The messages that the service sends to producers."""
        messages: SimpleQueue[tuple[str, str]] = SimpleQueue()

        def send(recipient: str, message: str, once_key: str = "") -> bool:
            del once_key
            messages.put((recipient, message))
            return True

        _ = self.enterContext(mock.patch.object(admission_alerts, "send_admission_alert", send))
        return messages

    def assert_no_message(self) -> None:
        """Wait for each notice thread that started, then read an empty list."""
        for thread in threading.enumerate():
            if thread.name == "admission-permission-notice":
                thread.join(TEST_HANG_GUARD_SECS)
        self.assertTrue(self.producer_messages.empty())

    def private_builds_page(self) -> None:
        """Give the Builds page private readings. The service fixture starts after this and sets its own configuration."""
        page = MemoryFeedFixture()
        self.addCleanup(page.doCleanups)
        page.setUp()

    def wait_texts(self, asked: wire.PlacementRequest) -> tuple[str, str]:
        """Send the request again; return the text of the run log and the wait text of the Builds page row."""
        with redirect_stderr(io.StringIO()):
            _ = self.case.fixture.server.run_pass()
            reply, = self.case.replies(asked)
        assert isinstance(reply, wire.PlacementWait), reply
        written = io.StringIO()
        with mock.patch.dict(os.environ, {"BUILD_QUEUE_LOCAL_REASON": ""}), redirect_stderr(written):
            output = client.WaitOutput()
            output.placement_notices(reply, placement_events=False)
            if isinstance(reply.wait, wire.Wait):
                output(reply.wait, since=reply.since)
            elif isinstance(reply.wait, wire.PlacementResourceWait):
                output.resource_wait(reply.wait)
        published = self.case.fixture.server.published
        assert isinstance(published, service.PublishedReplies)
        reading = published.view.reading
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
            row = next(row for row in memory_feed.reading()["waiters"] if row["since"] == asked.since)
        # The tooltip shows the reason of a row that no machine can take, and the machine reasons of each other row.
        return written.getvalue(), row.get("candidate_reasons", "") if row.get("targets") else row["reason"]

    def test_a_mac_permission_without_a_mac_lane_says_so_and_tells_the_producer_once(self) -> None:
        # List 6427: a hand command waited for natedev, and no message said that its Mac permission had no effect.
        self.private_builds_page()
        sentence = "This repository has no place on the Mac, so the permission has no effect."
        registry = self.case.fixture.root / "build_targets.conf"
        both_on = "enabled.mac=on\nenabled.natedev=on\n"
        for name, gate, settings in (
                ("a missing lane", False, both_on),
                ("a gate", True, both_on),
                ("the Mac is off and the lane is missing", False, "enabled.mac=off\n"),
                ("each machine is excluded", False, "enabled.mac=on\nenabled.natedev=off\n"),
                ("a lane of 0", False, both_on + "lanes.mac.childtrial=0\n")):
            with self.subTest(name):
                _ = write_config_fixture(registry, settings)
                messages = self.producer_messages
                asked = self.childtrial_command(gate=gate)
                _ = self.send(asked)
                self.assertIn(sentence, self.wait_texts(asked)[0])
                recipient, message = messages.get(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(recipient, "bob")
                self.assertEqual(message.splitlines(), [
                    "Build queue: your machine permission for builds on mac, repository childtrial.", sentence])
                second = self.next_childtrial_command(gate=gate)
                _ = self.send(second)
                for run in (asked, asked, second):
                    for text in self.wait_texts(run):
                        self.assertEqual(text.count(sentence), 1, text)
                self.case.fixture.restart()
                for run in (asked, second, self.next_childtrial_command(gate=gate)):
                    _ = self.send(run)
                    for text in self.wait_texts(run):
                        self.assertEqual(text.count(sentence), 1, text)
                self.assert_no_message()
                key = service.permission_key(str(self.showrunner.id), "mac")
                permission = self.case.fixture.server.machine_permissions[key]
                self.assertEqual((permission.pinned, permission.run), (wire.NO_RUN, wire.NO_RUN), "the permission stays free")
                # A second permission keeps the text of the run that waits, and its own first run sends its own message.
                later = self.childtrial_command(gate=gate)
                for text in self.wait_texts(asked):
                    self.assertIn(sentence, text)
                self.assert_no_message()
                _ = self.send(later)
                self.assertIn(sentence, messages.get(timeout=TEST_HANG_GUARD_SECS)[1])
                self.case.fixture.server.machine_permissions.clear()

    def test_a_gate_with_no_mac_lane_says_so_while_the_mac_linux_guest_is_the_only_open_machine(self) -> None:
        # List 6427: the guest has too little disk space, so each machine is excluded, but the page keeps the guest as a target.
        self.private_builds_page()
        fixture = cast(PlacementFixture, self.case.fixture)
        _ = mac_linux_fixture(fixture)
        _ = write_config_fixture(fixture.root / "build_targets.conf", "targets=mac-linux,mac,natedev\nkind.mac=ssh\n"
            + "platform.mac=macos\nsettings.mac=mac_test.conf\nenabled.mac=on\nenabled.natedev=on\n"
            + "lanes.natedev.claude_commands=0\nlanes.mac-linux.claude_commands=1\n")
        _ = self.producer_messages
        asked = self.childtrial_command(gate=True)
        asked = replace(asked, constraints=replace(asked.constraints, candidates=(
            mac_linux_candidate(), *asked.constraints.candidates)))
        _ = self.send(asked)
        _ = publish_candidate(fixture, fixture.server.placement_requests[asked.episode], placement.TemporaryExclusion("disk"))
        for text in self.wait_texts(asked):
            self.assertIn("mac-linux: the target needs more disk space", text)
            self.assertEqual(text.count(placement.MAC_PERMISSION_WITHOUT_PLACE), 1, text)

    def test_a_mac_permission_without_a_mac_lane_changes_no_wait(self) -> None:
        # List 6427: the run keeps the candidates, the route and the place of a run with no permission.
        self.private_builds_page()
        server = self.case.fixture.server
        _ = write_config_fixture(self.case.fixture.root / "build_targets.conf", "enabled.mac=on\n")
        _ = self.producer_messages
        plain = self.childtrial_command(machine="")
        _ = self.send(plain)
        asked = self.childtrial_command()
        _ = self.send(asked)
        first, second = (server.placement_requests[run.episode] for run in (plain, asked))
        self.assertEqual(second.constraints, first.constraints)
        self.assertEqual(second.route, first.route)
        self.assertNotIn(asked.episode, server.pinned_episodes)
        places = [place.episode for place in sorted(server.places.values(), key=lambda place: place.since)]
        self.assertEqual(places, [plain.episode, asked.episode])
        self.assertIn("This repository has no place on the Mac", self.wait_texts(asked)[0])
        self.assertNotIn("This repository has no place on the Mac", self.wait_texts(plain)[0])

    def test_a_mac_permission_for_another_cause_says_nothing_about_a_place(self) -> None:
        # List 6427: only a missing lane or a lane of 0 gives the sentence, and only for a Mac permission.
        self.private_builds_page()
        fixture = cast(PlacementFixture, self.case.fixture)
        registry = fixture.root / "build_targets.conf"
        for name, machine, settings in (
                ("the Mac is off", "mac", "enabled.mac=off\nlanes.mac.childtrial=1\n"),
                ("the Mac is busy", "mac", "enabled.mac=on\nlanes.mac.childtrial=1\n"),
                ("no permission", "", "enabled.mac=on\nlanes.mac.childtrial=0\n"),
                ("a permission for natedev", "natedev", "enabled.mac=on\nlanes.mac.childtrial=0\n"),
                ("a permission for natedev with a lane of 0", "natedev", "enabled.mac=on\nlanes.natedev.claude_commands=0\n")):
            with self.subTest(name):
                _ = write_config_fixture(registry, settings)
                _ = self.producer_messages
                asked = self.childtrial_command(machine=machine)
                _ = self.send(asked)
                busy = name == "the Mac is busy"
                if busy:
                    _ = publish_candidate(fixture, fixture.server.placement_requests[asked.episode],
                                          placement.TemporaryExclusion("busy"))
                texts = self.wait_texts(asked)
                for text in texts:
                    self.assertNotIn("has no place on the Mac", text)
                if busy:
                    self.assertEqual(texts[0], "waiting for mac: busy\n")
                self.assert_no_message()
                self.case.fixture.server.machine_permissions.clear()

    def test_a_permission_that_applies_keeps_the_saved_format(self) -> None:
        # List 6427: an older state has no without_place field, and a permission that applies writes none.
        _ = self.allow()
        fixture = self.case.fixture
        saved = cast(dict[str, dict[str, dict[str, object]]], json.loads((fixture.state_dir / "state.json").read_text()))
        key = service.permission_key(str(self.showrunner.id), "mac")
        self.assertNotIn("without_place", saved["machine_permissions"][key])
        fixture.restart()
        self.assertEqual(fixture.server.machine_permissions[key].without_place, ())

    def permitted_ask(self, kind: wire.PlacementRequest, candidates: tuple[placement.PlacementCandidate, ...],
                      machine: str, run: wire.RunIdentity) -> wire.PlacementRequest:
        """Permit the machine for the next run, then make a claude_commands request of this kind."""
        _ = self.allow(machine=machine, words="a proof of List 2754")
        self.as_showrunner()
        return replace(kind, episode=uuid.uuid4().hex, run=run, profile=replace(kind.profile, repo="claude_commands"),
                       constraints=replace(kind.constraints, candidates=candidates))

    def test_an_unused_permission_ends_at_its_time(self) -> None:
        _ = self.allow()
        self.case.fixture.clock.advance(3600)
        self.as_showrunner()
        _, written = self.step()
        self.assertNotIn("pinned", written)
        self.assertEqual(self.case.fixture.server.machine_permissions, {})

    def test_a_pinned_run_that_waits_past_the_end_keeps_the_pin_until_its_assignment(self) -> None:
        # fusion 17:50 +07 Dec 18: a busy Mac kept the pinned run in line past --until, and the resend lost the pin.
        _ = self.allow()
        self.as_showrunner()
        first, _ = self.step()
        server = self.case.fixture.server
        # A busy Mac closes the attempt, and the queue forgets the episode's request (admission_service.py, ended episodes).
        _ = server.placement_requests.pop(first.episode)
        _ = server.placement_request_digests.pop(first.episode, None)
        _ = server.pinned_episodes.pop(first.episode, None)
        self.case.fixture.clock.advance(3600)
        _, written = self.step(wire.RunIdentity(first.owner.pid + 1, first.owner.start_time))
        self.assertNotIn("pinned", written, "another run of the member does not take the pin past the end")
        key = service.permission_key(str(self.showrunner.id), "mac")
        self.assertIn(key, server.machine_permissions, "another run of the member leaves the waiting pin")
        _, written = self.step(first.run, assign=True)
        self.assertIn("producer bob pinned this run of builds to mac", written)
        self.assertEqual(server.machine_permissions[key].run, first.run, "the assignment takes the permission")

    def test_a_second_run_of_the_unit_leaves_the_permission_to_the_pinned_run_that_waits(self) -> None:
        # dwight, Dec 22: a later test of the same unit got the Mac place first and took the permission of the waiting probe.
        _ = self.allow()
        self.as_showrunner()
        first, _ = self.step()
        server = self.case.fixture.server
        second = wire.RunIdentity(first.owner.pid + 1, first.owner.start_time)
        self.assertEqual(self.pin(second), [wire.MachinePin("")], "verify.sh shows the pin only to the pinned run")
        _, written = self.step(second)
        self.assertNotIn("pinned", written)
        self.assertEqual(self.pin(first.run), [wire.MachinePin("mac", "bob", "Mac proof for List 2602")])
        key = service.permission_key(str(self.showrunner.id), "mac")
        self.assertEqual(server.machine_permissions[key].pinned, first.run)
        # A busy Mac closes the attempt, and the pinned run sends its step again.
        _ = server.placement_requests.pop(first.episode)
        _ = server.placement_request_digests.pop(first.episode, None)
        _ = server.pinned_episodes.pop(first.episode, None)
        _, written = self.step(first.run, assign=True)
        self.assertIn("producer bob pinned this run of builds to mac", written)
        self.assertEqual(server.machine_permissions[key].run, first.run)

    def test_the_next_run_gets_the_permission_when_the_pinned_run_ends_without_a_place(self) -> None:
        _ = self.allow()
        self.as_showrunner()
        first, _ = self.step()
        server = self.case.fixture.server
        second = wire.RunIdentity(first.owner.pid + 1, first.owner.start_time)
        with mock.patch.object(server, "_run_alive", return_value=False):
            self.assertEqual(self.pin(second), [wire.MachinePin("mac", "bob", "Mac proof for List 2602")])
            request, _ = self.step(second)
        key = service.permission_key(str(self.showrunner.id), "mac")
        self.assertEqual(server.pinned_episodes.get(request.episode), key, "the next run is pinned")
        self.assertEqual(server.machine_permissions[key].pinned, second)

    def test_a_new_permission_keeps_the_pin_of_the_run_that_waits(self) -> None:
        # L3116 (nate, dwight Dec 19 01:28 +07): a second permission replaced the first, and the waiting run lost the pin.
        _ = self.allow()
        self.as_showrunner()
        first, _ = self.step()
        server = self.case.fixture.server
        key = service.permission_key(str(self.showrunner.id), "mac")
        self.assertEqual(server.machine_permissions[key].pinned, first.run)
        _ = self.allow(words="a second window")
        self.as_showrunner()
        self.assertEqual(server.machine_permissions[key].pinned, first.run, "the new permission keeps the waiting pin")
        # A busy Mac closes the attempt, and the run sends a new step (admission_service.py, ended episodes).
        _ = server.placement_requests.pop(first.episode)
        _ = server.placement_request_digests.pop(first.episode, None)
        _ = server.pinned_episodes.pop(first.episode, None)
        _, written = self.step(first.run, assign=True)
        self.assertIn("producer bob pinned this run of builds to mac", written)
        self.assertEqual(server.machine_permissions[key].run, first.run, "the assignment takes the new permission")

    def test_an_unreadable_step_in_line_at_the_grant_names_the_permission(self) -> None:
        # L3116: the refusal named only the repository path and hid that the permission went to the next run.
        self.as_showrunner()
        first, _ = self.step()
        _ = self.allow()
        self.as_showrunner()
        request = replace(self.case.request(names=None), run=first.run)
        unreadable = replace(request, constraints=replace(request.constraints, repository="."))
        with redirect_stderr(io.StringIO()):
            refusals = named_refusals(self.case.replies(unreadable))
        self.assertEqual(refusals, [named_machines.unreadable_refusal(
            "its repository path is not absolute", named_machines.NotProducer("the showrunner builds", str(self.showrunner.id)))
            + " Producer bob gave builds a mac permission, and this run was in line at the grant,"
            + " so the permission goes to the next run."])

    def test_natedev_is_the_local_route(self) -> None:
        permission = wire.MachinePermission("1", "builds", "bob", "natedev", "proof", 0.0)
        self.assertEqual(named_machines.permission_route(permission),
                         target_config.LocalRequired("producer bob pinned this run to natedev"))

    def test_only_a_producer_gives_a_permission_to_a_known_member_for_a_known_machine(self) -> None:
        peer, other = socket.socketpair()
        with peer, other:
            self.as_showrunner()
            self.assertEqual(self.case.fixture.server.handle_request(
                wire.MachinePermissionRequest("r", "builds", "mac", self.case.fixture.clock.now() + 60, "proof"),
                service.Connection(peer)),
                [wire.Refused("only a producer can give a machine permission; the caller is the showrunner builds")])
        self.assertEqual(self.allow(member="nobody"), [wire.Refused("no one staff member is named nobody")])
        self.assertEqual(self.allow(words=" "), [wire.Refused(
            "a machine permission needs a staff member, a machine and the reason in words")])
        self.assertEqual(self.allow(minutes=0), [wire.Refused("a machine permission needs an end time in the future")])
        self.assertEqual(self.allow(machine="natedev", words="Mac reserved for the shots"), [wire.Refused(
            'a natedev permission needs a test that cannot pass on macOS ("Mac reserved for the shots"). '
            + "To keep tests off the Mac, use /build:mac block <why> hours N. Tests skip a held Mac. "
            + "/build:status shows the hold. The hold ends at its expiry")])
        refusal, = self.allow(machine="mars")
        self.assertIsInstance(refusal, wire.Refused)
        self.assertTrue(isinstance(refusal, wire.Refused) and refusal.reason.startswith("no machine is named mars"))
        self.assertEqual(self.case.fixture.server.machine_permissions, {})

    def test_a_refused_request_does_not_take_the_permission(self) -> None:
        _ = self.allow()
        self.as_showrunner()
        request = self.case.request(names=None)
        unsent = replace(request, constraints=replace(request.constraints, command_kind=placement.CommandKindNotSent()))
        with redirect_stderr(io.StringIO()):
            refusals = named_refusals(self.case.replies(unsent))
        self.assertEqual(refusals, [named_machines.NO_COMMAND_KIND])
        permission = self.case.fixture.server.machine_permissions[service.permission_key(str(self.showrunner.id), "mac")]
        self.assertIsInstance(permission.run, wire.NoRun, "the refused request leaves the permission unused")

    def test_a_permitted_run_keeps_only_the_permitted_machine(self) -> None:
        _ = self.allow()
        self.as_showrunner()
        first, _ = self.step()
        saved = self.case.fixture.server.placement_requests[first.episode].constraints
        self.assertEqual(saved.selection, placement.PinnedHost("mac"))
        self.assertTrue(saved.candidates)
        self.assertEqual({candidate.destination.target for candidate in saved.candidates}, {"mac"})

    def test_the_client_returns_the_permission_that_the_service_gave(self) -> None:
        # builds 17:50 (dwight): the client called the granted answer invalid after the service had saved the permission.
        self.case.role_for(named_machines.ProducerCaller("bob"))
        until = self.case.fixture.clock.now() + 3600
        with self.case.fixture.serving(), redirect_stderr(io.StringIO()):
            reply = client.allow_machine("builds", "mac", until, "Mac proof for List 2602")
        self.assertEqual(reply, wire.MachinePermissionGranted("builds", "mac", until))
        self.assertIn(service.permission_key(str(self.showrunner.id), "mac"), self.case.fixture.server.machine_permissions)

    def test_the_lean_client_reads_the_pin_that_verify_applies(self) -> None:
        # L643: verify.sh reads the pin through machine_pin_client, which imports only the wire format.
        _ = self.allow()
        self.as_showrunner()
        with self.case.fixture.serving(), redirect_stderr(io.StringIO()):
            pin = machine_pin_client.machine_pin()
        self.assertEqual(pin, wire.MachinePin("mac", "bob", "Mac proof for List 2602"))
        self.assertIsInstance(self.case.fixture.server.machine_permissions[service.permission_key(str(self.showrunner.id), "mac")].run,
                              wire.NoRun, "a pin read binds no run")

    def test_the_lean_client_sends_its_run_so_a_run_in_line_at_the_grant_reads_no_pin(self) -> None:
        # L3152: verify.sh reads the pin at each verify call; BUILDLOG_RUN names the run that asks.
        self.as_showrunner()
        waiting, _ = self.step()
        assert isinstance(waiting.run, wire.RunIdentity)
        _ = self.allow()
        self.as_showrunner()
        with (self.case.fixture.serving(), redirect_stderr(io.StringIO()),
              mock.patch.dict(os.environ, {"BUILDLOG_RUN": f"{waiting.run.pid}:{waiting.run.start_time}"})):
            pin = machine_pin_client.machine_pin()
        self.assertEqual(pin, wire.MachinePin(""))

    def held_run(self) -> tuple[wire.RunIdentity, wire.RunIdentity]:
        """A run whose first step took the Mac permission, and another run of the same member."""
        _ = self.allow()
        self.as_showrunner()
        first, _ = self.step(assign=True)
        assert isinstance(first.run, wire.RunIdentity)
        permission = self.case.fixture.server.machine_permissions[service.permission_key(str(self.showrunner.id), "mac")]
        self.assertEqual(permission.run, first.run, "the first step took the permission")
        return first.run, wire.RunIdentity(first.run.pid + 1, first.run.start_time)

    def test_a_later_step_reads_the_permission_that_the_first_step_took(self) -> None:
        # The answer named only a permission that no run took, so the second step of a verify.sh list lost its pin.
        holder, other = self.held_run()
        permissions = dict(self.case.fixture.server.machine_permissions)
        self.assertEqual(self.pin(holder), [wire.MachinePin("mac", "bob", "Mac proof for List 2602")])
        self.assertEqual(self.pin(other), [wire.MachinePin("")], "the holder lives")
        self.assertEqual(self.pin(wire.NO_RUN), [wire.MachinePin("")], "a call outside a run holds nothing")
        self.assertEqual(self.case.fixture.server.machine_permissions, permissions, "the question takes nothing")

    def test_a_later_verify_call_of_the_holder_can_use_env_and_fetch(self) -> None:
        # A verify.sh list starts one call for each step, and each call asks the queue. The parser, the client and the service are real.
        holder, other = self.held_run()
        direct = Path(__file__).resolve().parents[1] / "direct"
        repository = self.case.fixture.root / "fetch-repository"
        _ = subprocess.run(["git", "init", "-q", str(repository)], check=True, timeout=TEST_HANG_GUARD_SECS)
        _ = (repository / ".gitignore").write_text("target/\n")
        script = "\n".join((
            "set -u",
            shell_functions(direct / "verify.sh", "read_machine_pin", *PARSER_FUNCTIONS),
            f"VERIFY_START_DIR={shlex.quote(str(direct))} MACHINE_PIN= MACHINE_PIN_READ=0 CMD=test",
            "VERIFY_CALL_ENVIRONMENT=(SHOTS=1)",
            "parse_routing_arguments sample --env SHOTS --fetch target/shots",
            'printf "%s\\n" "$MAC_ONLY" "$MAC_REASON" "$MAC_FETCH"'))

        def second_step(run: wire.RunIdentity) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["bash", "-c", script], cwd=repository, text=True, capture_output=True,
                                  env={**os.environ, "BUILDLOG_RUN": f"{run.pid}:{run.start_time}"}, timeout=TEST_HANG_GUARD_SECS)

        with self.case.fixture.serving(), redirect_stderr(io.StringIO()):
            held, refused = second_step(holder), second_step(other)
        self.assertEqual((held.returncode, held.stdout, held.stderr),
                         (0, "1\nproducer bob: Mac proof for List 2602\ntarget/shots\n", ""))
        self.assertEqual((refused.returncode, refused.stderr), (2, f"verify.sh: {ENV_NEEDS_MAC_PIN}\n"))

    def test_no_other_run_reads_the_permission_of_a_run_that_ended(self) -> None:
        _, other = self.held_run()
        with mock.patch.object(self.case.fixture.server, "_run_alive", return_value=False):
            self.assertEqual(self.pin(other), [wire.MachinePin("")])

    def test_the_holder_reads_its_permission_after_the_end_time(self) -> None:
        holder, other = self.held_run()
        self.case.fixture.clock.advance(3600)
        self.assertEqual(self.pin(holder), [wire.MachinePin("mac", "bob", "Mac proof for List 2602")])
        self.assertEqual(self.pin(other), [wire.MachinePin("")])

    def test_the_holder_reads_its_own_permission_before_an_older_unused_one(self) -> None:
        holder, other = self.held_run()
        server, member = self.case.fixture.server, str(self.showrunner.id)
        unused = wire.MachinePermission(member, "builds", "bob", "natedev", "a Linux proof", self.case.fixture.clock.now() + 60)
        server.machine_permissions = {service.permission_key(member, "natedev"): unused, **server.machine_permissions}
        self.assertEqual(self.pin(holder), [wire.MachinePin("mac", "bob", "Mac proof for List 2602")])
        self.assertEqual(self.pin(other), [wire.MachinePin("natedev", "bob", "a Linux proof")])

    def test_a_later_repair_step_of_the_holder_stays_on_natedev(self) -> None:
        # verify.sh sends the macos fact for each step of a Mac pin; a step that writes the tree runs on natedev.
        holder, _ = self.held_run()
        request = self.case.request(names=None, facts=("macos", "tree-write"), command=("cargo", "mend", "--fix"))
        # With the Mac as a candidate, a pin would show.
        both = (*request.constraints.candidates, local_candidate(self.case.fixture))
        self.assertEqual({candidate.destination.target for candidate in both}, {"mac", "natedev"})
        request = replace(request, episode=uuid.uuid4().hex, run=holder,
                          constraints=replace(request.constraints, candidates=both))
        self.assertEqual(self.send(request), "")
        saved = self.case.fixture.server.placement_requests[request.episode]
        self.assertNotIsInstance(saved.constraints.selection, placement.PinnedHost)
        self.assertEqual(saved.constraints.candidates, both)
        self.assertEqual(saved.route, target_config.WRITES_TREE)

    def test_a_repeat_send_passes_as_the_first_send_and_takes_no_permission_again(self) -> None:
        # bob 00:54, point 2: the repeat send keeps the pinned route and candidates of the first send.
        _ = self.allow()
        self.as_showrunner()
        first, _ = self.step()
        kept = self.case.fixture.server.placement_requests[first.episode]
        permission = self.case.fixture.server.machine_permissions[service.permission_key(str(self.showrunner.id), "mac")]
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(named_refusals(self.case.replies(first)), [])
        self.assertNotIn("pinned", stderr.getvalue(), "the repeat send takes no permission")
        self.assertEqual(self.case.fixture.server.machine_permissions[service.permission_key(str(self.showrunner.id), "mac")], permission)
        saved = self.case.fixture.server.placement_requests[first.episode]
        self.assertEqual((saved.route, saved.constraints.selection, saved.constraints.candidates),
                         (kept.route, kept.constraints.selection, kept.constraints.candidates))

    def test_a_repeat_send_of_an_ask_from_before_the_permission_keeps_its_first_route(self) -> None:
        # bob 00:54, point 2: a permission given after the first send changes nothing for a repeat send of its bytes.
        self.as_showrunner()
        first, _ = self.step()
        kept = self.case.fixture.server.placement_requests[first.episode]
        _ = self.allow()
        self.as_showrunner()
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(named_refusals(self.case.replies(first)), [])
        self.assertNotIn("pinned", stderr.getvalue())
        permission = self.case.fixture.server.machine_permissions[service.permission_key(str(self.showrunner.id), "mac")]
        self.assertIsInstance(permission.run, wire.NoRun, "the repeat send leaves the permission for the next run")
        saved = self.case.fixture.server.placement_requests[first.episode]
        self.assertEqual((saved.route, saved.constraints.selection, saved.constraints.candidates),
                         (kept.route, kept.constraints.selection, kept.constraints.candidates))

    def test_a_second_permission_for_the_same_machine_is_refused_while_a_live_run_holds_one(self) -> None:
        _ = self.allow()
        self.as_showrunner()
        _ = self.step(assign=True)
        self.assertEqual(self.allow(), [wire.Refused(
            "a live run of builds holds a permission for mac until the run ends")])

    def test_a_unit_holds_a_mac_and_a_natedev_permission_at_one_time(self) -> None:
        # The key is the unit and the machine (L2602 part b, bob 20:10).
        _ = self.allow()
        self.as_showrunner()
        first, _ = self.step(assign=True)
        until = self.case.fixture.clock.now() + 3600
        self.assertEqual(self.allow(machine="natedev"), [wire.MachinePermissionGranted("builds", "natedev", until)])
        permissions = self.case.fixture.server.machine_permissions
        self.assertEqual(permissions[service.permission_key(str(self.showrunner.id), "mac")].run, first.run, "the live run keeps its Mac pin")
        self.assertNotIsInstance(permissions[service.permission_key(str(self.showrunner.id), "natedev")].run,
                                 wire.RunIdentity, "the natedev permission waits for the next run")

    def test_a_run_in_line_at_the_grant_does_not_take_the_permission(self) -> None:
        # nate's model: the next run goes there; an older waiting run keeps its place (L2602 part b, bob 20:10).
        self.as_showrunner()
        waiting, _ = self.step()
        _ = self.allow()
        self.as_showrunner()
        _, written = self.step(waiting.run)
        self.assertNotIn("pinned", written, "a run in line at the grant is not pinned")
        permission = self.case.fixture.server.machine_permissions[service.permission_key(str(self.showrunner.id), "mac")]
        self.assertNotIsInstance(permission.run, wire.RunIdentity)
        assert isinstance(waiting.run, wire.RunIdentity)
        following, _ = self.step(wire.RunIdentity(waiting.run.pid + 1, waiting.run.start_time))
        self.assertIn(following.episode, self.case.fixture.server.pinned_episodes, "the next run takes it")
        self.assertNotIn(waiting.episode, self.case.fixture.server.pinned_episodes)

    def pin(self, run: wire.RunIdentity | wire.NoRun) -> list[wire.Reply]:
        """verify.sh asks for the caller's pin at a verify call of the run (List 2602)."""
        peer, other = socket.socketpair()
        with peer, other:
            return self.case.fixture.server.handle_request(wire.MachinePinRequest(uuid.uuid4().hex, run=run),
                                                           service.Connection(peer))

    def test_a_worker_permission_does_not_change_the_runs_of_the_other_workers_of_its_unit(self) -> None:
        # L3152 (nate, I538): dwight's Mac permission for trace473 pinned the runs of impl8, a worker of the same unit.
        unit = staff_row("unit", "startup", str(uuid.UUID(int=21)))
        named, other = (replace(staff_row("worker", name, str(uuid.UUID(int=number))), parent=staff.ReportsTo(unit.id))
                        for name, number in (("trace473", 22), ("impl8", 23)))
        self.case.fixture.member_row = lambda reference: named if reference == "trace473" else None
        _ = self.allow("trace473")
        key = service.permission_key(str(unit.id), "mac", str(named.id))
        self.assertEqual(self.case.fixture.server.machine_permissions[key].named_id, str(named.id),
                         "the unit holds the permission for its named worker")
        self.case.role_for(named_machines.NotProducer("the worker impl8", str(unit.id), staff_id=str(other.id)))
        request, written = self.step()
        self.assertEqual(self.pin(request.run), [wire.MachinePin("")])
        self.assertNotIn("pinned", written)
        self.assertNotIn(request.episode, self.case.fixture.server.pinned_episodes)
        self.case.role_for(named_machines.NotProducer("the worker trace473", str(unit.id), staff_id=str(named.id)))
        assert isinstance(request.run, wire.RunIdentity)
        run = wire.RunIdentity(request.run.pid + 1, request.run.start_time)
        self.assertEqual(self.pin(run), [wire.MachinePin("mac", "bob", "Mac proof for List 2602")])
        named_request, _ = self.step(run)
        self.assertEqual(self.case.fixture.server.pinned_episodes.get(named_request.episode), key, "the named worker's run")

    def test_a_worker_permission_leaves_the_waiting_run_of_another_worker_its_own_permission(self) -> None:
        # List 6007 (dwight, Dec 22): the new permission of test3 took the pin of a waiting run of the worker pin.
        unit = staff_row("unit", "errors", str(uuid.UUID(int=31)))
        older, newer = (replace(staff_row("worker", name, str(uuid.UUID(int=number))), parent=staff.ReportsTo(unit.id))
                        for name, number in (("pin", 32), ("test3", 33)))
        self.case.fixture.member_row = {"errors": unit, "test3": newer}.get
        as_older, as_newer = (named_machines.NotProducer(f"the worker {row.name}", str(unit.id), staff_id=str(row.id))
                              for row in (older, newer))
        _ = self.allow("errors", words="Mac probe")
        self.case.role_for(as_older)
        first, _ = self.step()
        assert isinstance(first.run, wire.RunIdentity)
        granted, = self.allow("test3", words="Mac test")
        self.assertIsInstance(granted, wire.MachinePermissionGranted)
        server = self.case.fixture.server
        unit_key = service.permission_key(str(unit.id), "mac")
        worker_key = service.permission_key(str(unit.id), "mac", str(newer.id))
        self.assertEqual(server.machine_permissions[unit_key].pinned, first.run, "the waiting run keeps its permission")
        self.assertEqual(server.machine_permissions[worker_key].pinned, wire.NO_RUN)
        self.case.role_for(as_newer)
        second = wire.RunIdentity(first.run.pid + 1, first.run.start_time)
        self.assertEqual(self.pin(second), [wire.MachinePin("mac", "bob", "Mac test")])
        request, _ = self.step(second)
        self.assertEqual(server.pinned_episodes[request.episode], worker_key)
        self.assertEqual(server.machine_permissions[worker_key].pinned, second)
        self.case.role_for(as_older)
        self.assertEqual(self.pin(first.run), [wire.MachinePin("mac", "bob", "Mac probe")])
        # A busy Mac closes the attempt, and the waiting run sends its step again.
        _ = server.placement_requests.pop(first.episode)
        _ = server.placement_request_digests.pop(first.episode, None)
        _ = server.pinned_episodes.pop(first.episode, None)
        _, written = self.step(first.run, assign=True)
        self.assertIn("producer bob pinned this run of errors to mac: Mac probe", written)
        self.assertEqual(server.machine_permissions[unit_key].run, first.run)
        self.assertEqual(server.machine_permissions[worker_key].run, wire.NO_RUN, "the permission of test3 stays free for its run")

    def test_a_worker_permission_replaces_an_unused_permission_of_its_unit(self) -> None:
        unit = staff_row("unit", "errors", str(uuid.UUID(int=31)))
        worker = replace(staff_row("worker", "test3", str(uuid.UUID(int=33))), parent=staff.ReportsTo(unit.id))
        self.case.fixture.member_row = {"errors": unit, "test3": worker}.get
        _ = self.allow("errors")
        _ = self.allow("test3")
        self.assertEqual(list(self.case.fixture.server.machine_permissions),
                         [service.permission_key(str(unit.id), "mac", str(worker.id))])

    def test_a_saved_worker_permission_without_the_worker_in_its_key_keeps_its_waiting_run(self) -> None:
        # List 6007: a reload finds the key of the unit and the machine for a permission that names a worker.
        unit = staff_row("unit", "errors", str(uuid.UUID(int=31)))
        worker = replace(staff_row("worker", "test3", str(uuid.UUID(int=33))), parent=staff.ReportsTo(unit.id))
        self.case.fixture.member_row = {"test3": worker}.get
        _ = self.allow("test3")
        self.case.role_for(named_machines.NotProducer("the worker test3", str(unit.id), staff_id=str(worker.id)))
        request, _ = self.step()
        server = self.case.fixture.server
        old, key = service.permission_key(str(unit.id), "mac"), service.permission_key(str(unit.id), "mac", str(worker.id))
        server.machine_permissions = {old: server.machine_permissions[key]}
        server.pinned_episodes = {request.episode: old}
        server.persist()
        self.case.fixture.restart()
        server = self.case.fixture.server
        self.assertEqual(server.machine_permissions[key].pinned, request.run)
        self.assertEqual(server.pinned_episodes, {request.episode: key})

    def test_a_run_in_line_at_the_grant_gets_no_pin_at_a_later_verify_call(self) -> None:
        # L3152: verify.sh asks at each verify call, so a run that started before the grant asks after it.
        self.as_showrunner()
        waiting, _ = self.step()
        _ = self.allow()
        self.as_showrunner()
        self.assertEqual(self.pin(waiting.run), [wire.MachinePin("")])
        assert isinstance(waiting.run, wire.RunIdentity)
        following = wire.RunIdentity(waiting.run.pid + 1, waiting.run.start_time)
        self.assertEqual(self.pin(following), [wire.MachinePin("mac", "bob", "Mac proof for List 2602")])
        self.assertEqual(self.pin(wire.NO_RUN), [wire.MachinePin("mac", "bob", "Mac proof for List 2602")],
                         "a call outside a run is not in line")

    def test_a_worker_holds_the_permission_of_its_unit(self) -> None:
        unit = staff.StaffId("unit-id")
        worker = replace(self.showrunner, id=staff.StaffId("worker-id"), kind="worker", parent=staff.ReportsTo(unit))
        self.assertEqual(named_machines.permission_holder(worker), "unit-id")
        self.assertEqual(named_machines.permission_holder(self.showrunner), str(self.showrunner.id))

    def test_the_permission_survives_a_service_restart(self) -> None:
        _ = self.allow()
        self.case.fixture.restart()
        self.as_showrunner()
        _, written = self.step(assign=True)
        self.assertIn("pinned this run of builds to mac", written)


class FailedPinTests(unittest.TestCase):
    """List 2602 (bob 15:01 point 9): a pinned run's failed reservation after the permission's end stops the run."""

    def test_a_failed_reservation_after_the_end_ends_the_permission_and_tells_the_producer(self) -> None:
        fixture = self.enterContext(PlacementFixture())
        request = placement_request(fixture)
        assert isinstance(request.run, wire.RunIdentity)
        permission = wire.MachinePermission("unit-id", "builds", "bob", "mac", "proof", fixture.clock.now() + 60,
                                            request.run)
        fixture.server.machine_permissions["unit-id"] = permission
        _ = publish_candidate(fixture, request)
        assignment = assignment_for(fixture, request)
        sent: list[tuple[str, str]] = []
        delivered = threading.Event()

        def send(recipient: str, message: str, once_key: str = "") -> bool:
            del once_key
            sent.append((recipient, message))
            delivered.set()
            return True

        with mock.patch.object(admission_alerts, "send_admission_alert", send), redirect_stderr(io.StringIO()):
            _ = fixture.server.handle_request(wire.ClaimFailure("before", assignment, "blocked"))
            self.assertIn("unit-id", fixture.server.machine_permissions, "before the end the run keeps its pin")
            fixture.clock.advance(120)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            _ = fixture.server.handle_request(wire.ClaimFailure("after", assignment, "blocked"))
            self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
        self.assertEqual(fixture.server.machine_permissions, {})
        recipient, message = sent[0]
        self.assertEqual(recipient, "bob")
        self.assertIn("The mac reservation failed (blocked), so the run stops.", message)

    def test_a_declined_attempt_after_the_end_ends_the_permission(self) -> None:
        # bob 16:14, E1 point 7: a decline through ExecutionReport ends the pin like a claim failure.
        fixture = self.enterContext(PlacementFixture())
        request = placement_request(fixture)
        assert isinstance(request.run, wire.RunIdentity)
        fixture.server.machine_permissions["unit-id"] = wire.MachinePermission(
            "unit-id", "builds", "bob", "mac", "proof", fixture.clock.now() + 60, request.run)
        sent: list[str] = []
        delivered = threading.Event()

        def send(recipient: str, message: str, once_key: str = "") -> bool:
            del once_key
            sent.append(f"{recipient}: {message}")
            delivered.set()
            return True

        with mock.patch.object(admission_alerts, "send_admission_alert", send), redirect_stderr(io.StringIO()):
            fixture.clock.advance(120)
            authorized = authorize_mac(fixture, request)
            _ = fixture.server.handle_request(wire.ExecutionReport("declined", authorized.assignment, authorized.claim,
                execution_identity.ExecutionEvidenceUnavailable("the Mac declined", fixture.clock.now()),
                placement.AttemptDeclined("the Mac is busy"), placement.DispatchPathSettled()))
            self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
        self.assertEqual(fixture.server.machine_permissions, {})
        self.assertIn("The mac reservation failed (the Mac is busy), so the run stops.", sent[0])

    def test_a_decline_on_another_machine_keeps_the_permission(self) -> None:
        # bob 17:00, E1 point 3: only a step declined on the permission's own machine ends it.
        fixture = self.enterContext(PlacementFixture())
        request = placement_request(fixture)
        assert isinstance(request.run, wire.RunIdentity)
        permission = wire.MachinePermission("unit-id", "builds", "bob", "hana-gpu", "proof", fixture.clock.now() + 60,
                                            request.run)
        fixture.server.machine_permissions["unit-id"] = permission
        sent: list[str] = []

        def send(recipient: str, message: str, once_key: str = "") -> bool:
            del once_key
            sent.append(f"{recipient}: {message}")
            return True

        with mock.patch.object(admission_alerts, "send_admission_alert", send), redirect_stderr(io.StringIO()):
            fixture.clock.advance(120)
            authorized = authorize_mac(fixture, request)
            _ = fixture.server.handle_request(wire.ExecutionReport("declined", authorized.assignment, authorized.claim,
                execution_identity.ExecutionEvidenceUnavailable("the Mac declined", fixture.clock.now()),
                placement.AttemptDeclined("the Mac is busy"), placement.DispatchPathSettled()))
        self.assertEqual(fixture.server.machine_permissions, {"unit-id": permission})
        self.assertEqual(sent, [])


class PermissionEndTests(unittest.TestCase):
    def test_the_end_is_today_or_the_given_date(self) -> None:
        now = datetime(2026, 12, 9, 23, 30, tzinfo=UTC)
        self.assertEqual(client.permission_end("23:45", now), datetime(2026, 12, 9, 23, 45, tzinfo=UTC))
        # A time earlier today stays today; the command refuses it as past.
        self.assertEqual(client.permission_end("01:00", now), datetime(2026, 12, 9, 1, 0, tzinfo=UTC))
        self.assertEqual(client.permission_end("2026-12-10 01:00", now), datetime(2026, 12, 10, 1, 0, tzinfo=UTC))
        self.assertIsNone(client.permission_end("25:00", now))
        self.assertIsNone(client.permission_end("soon", now))


if __name__ == "__main__":
    _ = unittest.main()

class OldPermissionLoadTests(unittest.TestCase):
    """List 2602: permissions saved before the one-machine pin load, so live state needs no hand edit."""

    def test_old_permissions_load_and_a_taken_one_keeps_its_run_after_the_old_window(self) -> None:
        fixture = self.enterContext(PlacementFixture())
        request = placement_request(fixture)
        assert isinstance(request.run, wire.RunIdentity)
        run = request.run
        granted = fixture.clock.now()
        fixture.server.persist()
        path = fixture.state_dir / "state.json"
        state = cast(dict[str, object], json.loads(path.read_text()))
        # The live shapes of Dec 12: dwight's unused permission for fastest and the one the f010 run took.
        state["machine_permissions"] = {
            "fastest-id": {"kind": "MachinePermission", "member_id": "fastest-id", "member": "fastest", "producer": "dwight",
                           "machines": ["natedev"], "words": "before build", "granted_at": granted,
                           "run": {"kind": "NoRun"}},
            "f010-id": {"kind": "MachinePermission", "member_id": "f010-id", "member": "f010", "producer": "dwight",
                        "machines": ["natedev"], "words": "after build", "granted_at": granted,
                        "run": {"kind": "RunIdentity", "pid": run.pid, "start_time": run.start_time}}}
        _ = path.write_text(json.dumps(state))
        self.assertEqual(service.state_check(fixture.state_dir), 0)
        fixture.restart()
        # An older state keys a permission by its unit; the queue keys it by the unit and the machine (L2602 part b).
        f010, fastest = service.permission_key("f010-id", "natedev"), service.permission_key("fastest-id", "natedev")
        taken = fixture.server.machine_permissions[f010]
        self.assertEqual((taken.machine, taken.run), ("natedev", run))
        self.assertEqual(fixture.server.machine_permissions[fastest].machine, "natedev")
        self.assertEqual(taken.until, granted)
        # The live f010 run took its permission more than 60 minutes ago.
        fixture.clock.advance(3600 + 60)
        held = cast(Callable[[str, str, wire.PlacementRequest], tuple[str, wire.MachinePermission] | None],
                    getattr(fixture.server, "_held_permission"))
        with redirect_stderr(io.StringIO()):
            self.assertEqual(held("f010-id", "", request), (f010, taken), "the live run keeps its pin")
            self.assertIsNone(held("fastest-id", "", replace(request, run=wire.NO_RUN)), "an old unused permission ends")
        self.assertIn(f010, fixture.server.machine_permissions)
        self.assertNotIn(fastest, fixture.server.machine_permissions)
        fixture.restart()
        self.assertEqual(fixture.server.machine_permissions[f010], taken, "the new shape saves and loads")


class RequestFieldTests(unittest.TestCase):
    """List 2760 phase B: the facts, kind, reservation and aws_only fields replace the queue's reads of routes and argv."""

    def test_the_queue_builds_the_route_from_the_facts_field(self) -> None:
        case = ServiceCase(self.enterContext(AdmissionFixture()))
        cases: dict[str, tuple[wire.PlacementRequest, target_config.StepRoute]] = {
            "no field, a caller's local route": (
                case.request(names=None, route=target_config.LocalRequired("requires local files")),
                target_config.ANY_ELIGIBLE_TARGET),
            # linux-only keeps the Linux machines in the candidates and names none of them (L2602 part a).
            "linux-only": (case.request(names=None, facts=("linux-only",)), target_config.ANY_ELIGIBLE_TARGET),
            "a tree write the command proves": (
                case.request(names=None, facts=("tree-write",), command=("cargo", "fmt")), target_config.WRITES_TREE),
            "a tree write the command does not prove": (
                case.request(names=None, facts=("tree-write",), command=("cargo", "build")), target_config.ANY_ELIGIBLE_TARGET),
            "macos": (case.request(names=None, facts=("macos",)), target_config.MAC_ONLY),
            "a hand made run's local route": (
                replace(case.request(names=None, route=target_config.LocalRequired("the Mac cannot take the run")),
                        constraints=replace(case.request(names=None).constraints, command_kind=placement.HAND_MADE_KIND)),
                target_config.LocalRequired("the Mac cannot take the run")),
            "a gate": (case.request(names=("natedev",), route=target_config.LocalRequired("requires local files")),
                       target_config.ANY_ELIGIBLE_TARGET),
        }
        with mock.patch.object(named_machines, "local_machine", return_value="natedev"):
            for label, (request, route) in cases.items():
                with self.subTest(label):
                    self.assertEqual(named_machines.field_route(request), route)

    def test_a_request_with_no_command_kind_is_refused_for_every_caller(self) -> None:
        case = ServiceCase(self.enterContext(AdmissionFixture()))
        request = case.request(names=None)
        unsent = replace(request, constraints=replace(request.constraints, command_kind=placement.CommandKindNotSent()))
        for label, role in (("unit", named_machines.NotProducer("the unit verify")), ("producer", named_machines.ProducerCaller("bob"))):
            with self.subTest(label):
                case.role_for(role)
                self.assertEqual(case.replies(replace(unsent, episode=uuid.uuid4().hex)),
                                 [wire.Refused(named_machines.NO_COMMAND_KIND)])

    def test_the_new_fields_cross_the_wire_and_an_old_request_keeps_its_bytes(self) -> None:
        from scripts.aws_target.gate_pin import gate_pin

        fixture = self.enterContext(AdmissionFixture())
        request = readable(placement_request(fixture), fixture.root)
        line = wire.encode_request(request)
        for name in ('"facts"', '"reservation"', '"aws_only"'):
            self.assertNotIn(name, line, "a request with no fact, reservation or pin keeps the old bytes")
        filled = replace(request, identity=replace(request.identity, facts=("macos", "tree-write"),
                                                   reservation=wire.ParentReservation("parent-1")),
                         constraints=replace(request.constraints, aws_only=gate_pin("c7i.4xlarge", "us-east-2")))
        self.assertEqual(wire.parse_request(wire.encode_request(filled)), filled)
        old = line.replace('"kind":"PlacementRequest"', '"kind":"PlacementRequest","local_from_configuration":true', 1)
        self.assertNotEqual(old, line)
        self.assertEqual(wire.parse_request(old), request, "an older request's local mark has no reader")
