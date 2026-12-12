"""List 845, List 2602: only a producer session can ask the queue for a run on named machines."""
from __future__ import annotations

from contextlib import redirect_stderr
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import cached_property
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
from collections.abc import Callable
from typing import cast, override
import unittest
from unittest import mock
import uuid

from scripts.build_queue import admission_client as client
from scripts.build_queue import admission_service as service
from scripts.build_queue import admission_protocol as wire
from scripts.build_queue import execution_identity, named_machines, placement
from scripts.build_queue.admission_test_support import AdmissionFixture
from scripts.build_queue.admission_wire import NAMED_MACHINES_RULE, PRODUCER_RESOURCE
from scripts.build_queue.placement_test_support import (PlacementFixture, assignment_for, authorize_mac, placement_request,
                                                        publish_candidate)
from scripts.build_queue.queue_fixture import write_process
from scripts.build_targets import build_targets, target_config
from scripts.build_targets.test_targets import fixture_mac_mirror
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, write_config_fixture
from scripts.mac_test import claim_state, eligibility
from scripts.lib import build_folders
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

        Each staff row's open run is the chain folder; a record in another folder is not that row's.
        """
        record = (folder or self.sessions.parent) / "detached_runs" / "run-1.json"
        record.parent.mkdir(parents=True, exist_ok=True)
        _ = record.write_text(json.dumps({
            "run_id": "run-1", "status": "running", "session_dir": str(record.parent.parent), "worker": "fixture",
            "staff_id": owner, "label": "pair", "command": ["copies.py"], "log": "log", "started_at": 1.0,
            "pid": supervisor, "supervisor_started": supervisor_started, "director_dir": "", "done_message_file": ""}))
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

        return named_machines.caller_role(pid, proc=self.proc, sessions=self.sessions, member=ROWS.get, owner=owner)


class CallerRoleTests(unittest.TestCase):
    def chain(self) -> ProcessChain:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (folder / "sessions").mkdir()
        return ProcessChain(folder / "proc", folder / "sessions")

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
            "the unit verify", str(ROWS[UNIT_SESSION].id), session_id=str(ROWS[UNIT_SESSION].current_session)))

    def test_a_showrunner_session_is_not_a_producer(self) -> None:
        chain = self.chain()
        chain.claude(SHOWRUNNER_SESSION)
        write_process(chain.proc, TOOL_PID, parent=CLAUDE_PID, name="python3")
        self.assertEqual(chain.role(TOOL_PID), named_machines.NotProducer(
            "the showrunner builds", str(ROWS[SHOWRUNNER_SESSION].id),
            session_id=str(ROWS[SHOWRUNNER_SESSION].current_session)))

    def test_a_codex_worker_below_a_producer_is_refused(self) -> None:
        chain = self.chain()
        chain.claude(PRODUCER_SESSION)
        write_process(chain.proc, CODEX_PID, parent=CLAUDE_PID, name="codex-code-mode")
        write_process(chain.proc, TOOL_PID, parent=CODEX_PID, name="python3")
        self.assertEqual(chain.role(TOOL_PID), named_machines.NotProducer("a Codex worker"))

    def test_a_detached_run_is_proved_by_its_run_record(self) -> None:
        bob = str(ROWS[PRODUCER_SESSION].id)
        verify = str(ROWS[UNIT_SESSION].id)
        cases: dict[str, tuple[str, int, str, named_machines.CallerRole]] = {
            "a producer run": (bob, SUPERVISOR_PID, "700", named_machines.ProducerCaller("bob")),
            "a unit run": (verify, SUPERVISOR_PID, "700", named_machines.NotProducer(
                "the unit verify", verify, session_id=str(ROWS[UNIT_SESSION].current_session))),
            "no staff row": (str(uuid.UUID(int=9)), SUPERVISOR_PID, "700",
                             named_machines.NotProducer("a detached run with no staff row")),
            "a record of another supervisor": (bob, SUPERVISOR_PID + 1, "700", named_machines.NotProducer(
                "a detached run whose supervisor is not on its process chain")),
            "a reused supervisor pid": (bob, SUPERVISOR_PID, "999", named_machines.NotProducer(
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
                    session_id=str(ROWS[UNIT_SESSION].current_session)))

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

    def request(self, *, caller_supplied: bool = False,
                route: target_config.StepRoute = target_config.ANY_ELIGIBLE_TARGET,
                names: tuple[str, ...] | None = ("natedev", "mac-linux"),
                command: tuple[str, ...] | None = None,
                asked: tuple[str, ...] = (), facts: tuple[wire.StepFactWord, ...] = ()) -> wire.PlacementRequest:
        request = readable(placement_request(self.fixture), self.fixture.root)
        targets = None if names is None else placement.GateTargets(names, (), caller_supplied)
        # The client sets the asked field from the caller's own word (List 2760).
        words = asked or (names if caller_supplied and names is not None else ())
        constraints = request.constraints if command is None else replace(request.constraints, command=command)
        return replace(request, identity=replace(request.identity, gate_targets=targets,
                                                 asked=wire.AskedMachines(words) if words else wire.NO_ASKED_MACHINE,
                                                 facts=facts), route=route, constraints=constraints)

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

    def test_a_unit_that_names_machines_is_refused_with_one_line(self) -> None:
        case = self.service()
        case.role_for(named_machines.NotProducer("the unit verify"))
        self.assertEqual(case.replies(case.request(caller_supplied=True)), [wire.Refused(
            REFUSAL_HEAD
            + "This run asks for natedev, mac-linux, and the caller is the unit verify.")])
        self.assertEqual(case.peers, [os.getpid()])

    def test_a_verify_target_pin_is_a_named_machine(self) -> None:
        case = self.service()
        case.role_for(named_machines.NotProducer("a Codex worker"))
        request = case.request(names=None, route=target_config.PinnedTarget("mac-linux"), asked=("mac-linux",))
        self.assertEqual(case.replies(request), [wire.Refused(
            REFUSAL_HEAD
            + "This run asks for mac-linux, and the caller is a Codex worker.")])
        # The route alone names no machine (List 2760).
        refusals = named_refusals(case.replies(case.request(names=None, route=target_config.PinnedTarget("mac-linux"))))
        self.assertFalse([reason for reason in refusals if "This run asks for mac-linux" in reason])

    def test_a_gate_with_one_configured_target_names_no_machine(self) -> None:
        # Live Dec 12: the natedev lane was 0 and Mac Linux was off, so a merge gate had only claude-aws.
        case = self.service()
        case.role_for(named_machines.NotProducer("the unit natemerge"))
        route = target_config.PinnedTarget("claude-aws")
        self.assertEqual(named_refusals(case.replies(case.request(names=("claude-aws",), route=route))), [])
        self.assertEqual(named_refusals(case.replies(case.request(caller_supplied=True, names=("claude-aws",), route=route))),
                         [REFUSAL_HEAD + "This run asks for claude-aws, and the caller is the unit natemerge."])

    def test_a_verify_mac_pin_is_a_named_machine(self) -> None:
        case = self.service()
        case.role_for(named_machines.NotProducer("the unit verify"))
        verify_pin = target_config.step_route(local=False, mac_only=False, target="mac", writes_tree=False)
        self.assertEqual(case.replies(case.request(names=None, route=verify_pin, asked=("mac",))), [wire.Refused(
            REFUSAL_HEAD + "This run asks for mac, and the caller is the unit verify.")])

    def test_a_local_route_asks_for_natedev_only_when_the_caller_chose_it(self) -> None:
        refused: list[wire.Reply] = [
            wire.Refused(REFUSAL_HEAD + "This run asks for natedev, and the caller is the unit verify.")]
        case = self.service()
        case.role_for(named_machines.NotProducer("the unit verify"))
        cases: dict[str, tuple[wire.PlacementRequest, list[wire.Reply]]] = {
            "--local": (case.request(names=None, route=target_config.LOCAL_CALLER, asked=("natedev",)), refused),
            "a tree write the command proves": (case.request(
                names=None, facts=("tree-write",), command=("cargo", "clippy", "--fix")), []),
            # A route alone asks for nothing; the queue builds the route from the fields (List 2760).
            "a local route with no asked machine": (case.request(names=None, route=target_config.LOCAL_CALLER), []),
        }
        for label, (request, expected) in cases.items():
            with self.subTest(label):
                self.assertEqual([reply for reply in case.replies(request) if reply in refused], expected)


    def test_candidates_or_a_local_claim_that_the_queue_configuration_does_not_make_name_machines(self) -> None:
        # The client reads the configuration with the caller's CONF_DIR; the queue reads it again (bob 15:01, point 3).
        allowed, off = placement.AllowedHost(), placement.FixedExclusion("switched off")
        unit = named_machines.NotProducer("the unit verify")
        cases: dict[str, tuple[dict[str, placement.AllowedHost | placement.FixedExclusion], list[str]]] = {
            "the candidates leave out an allowed natedev": (
                {"mac": allowed, "natedev": allowed},
                [REFUSAL_HEAD + "This run asks for mac, and the caller is the unit verify."]),
            "the left-out natedev is off": ({"mac": allowed, "natedev": off}, []),
            "no reading": ({}, []),
            "only targets outside the reading (Hana GPU)": ({"natedev": allowed}, []),
        }
        for label, (reading, expected) in cases.items():
            with self.subTest(label):
                case = self.service()
                case.role_for(unit)
                request = case.request(names=None)
                # The step's repository is a configured repository: a local claim reads only those (bob 00:54, point 1).
                with mock.patch.object(build_targets, "current_fixed_eligibility", return_value=reading), \
                        mock.patch.object(named_machines, "local_machine", return_value="natedev"), \
                        mock.patch.object(build_folders, "repo_word", return_value="hana"), \
                        mock.patch.object(build_folders, "verified_main_checkouts", return_value={"hana": case.fixture.root}):
                    self.assertEqual(named_refusals(case.replies(request)), expected)

    def test_the_configured_default_and_a_producer_pass(self) -> None:
        cases = {
            "configured default": (named_machines.NotProducer("the unit verify"), False),
            "producer": (named_machines.ProducerCaller("bob"), True),
        }
        for label, (role, caller_supplied) in cases.items():
            with self.subTest(label):
                case = self.service()
                case.role_for(role)
                self.assertEqual(named_refusals(case.replies(case.request(caller_supplied=caller_supplied))), [])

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
        request = case.request(caller_supplied=True)
        refusal, = named_refusals(case.replies(request))
        self.assertIn("the caller is unproved: the session registry is unreadable (", refusal)
        self.assertIn("session_retries.conf", refusal)
        _ = retries.write_text(settings)
        self.assertEqual(named_refusals(case.replies(request)), [])

        case = self.service()
        case.role_for(named_machines.NotProducer("the unit verify"))
        self.assertEqual(named_refusals(case.fixture.server.handle_request(case.request(caller_supplied=True))), [])
        self.assertEqual(case.peers, [])


MAC_FACT_REFUSAL = (REFUSAL_HEAD + "This run asks for macos, and the queue cannot prove it: it is not a Mac job of the "
                    + "code (the nightly run or the folder sweep), no earlier lint step of this "
                    + "run failed on the Mac, and it is not a lint step under a natedev hold.")
LINUX_FACT_REFUSAL = (REFUSAL_HEAD + "This run asks for linux-only, and the queue cannot prove it: no earlier lint step "
                      + "of this run failed on natedev, and no earlier Mac step of this run skipped Linux-only code of "
                      + "this package.")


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

    def test_a_hand_needs_linux_only_is_refused_with_one_line(self) -> None:
        self.assertEqual(self.unit_step(needs(placement_request(self.fixture), "linux-only")), [LINUX_FACT_REFUSAL])

    def test_a_mac_step_that_skipped_linux_only_code_proves_linux_only(self) -> None:
        checked: list[str] = []

        def skipped(target: str, constraints: placement.PlacementConstraints) -> bool:
            checked.append(f"{target} {constraints.package}")
            return True

        first = placement_request(self.fixture)
        self.finish_on_mac(first, 0)
        self.fixture.linux_only_after_mac = skipped
        self.assertEqual(self.unit_step(self.later_step(first, "linux-only")), [])
        self.assertEqual(checked, ["mac hana"])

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
        return case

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

    def test_the_reading_decides_candidates_and_a_local_claim(self) -> None:
        asks_natedev = [REFUSAL_HEAD + "This run asks for natedev, and the caller is the unit verify."]
        cases: dict[str, tuple[bool, bool, list[str]]] = {
            "the candidates leave out an allowed Mac": (True, False, asks_natedev),
            "the left-out Mac is excluded": (False, False, []),
            # The queue builds the route from the fields, so a caller's local route asks for nothing (List 2760).
            "a local route with an allowed Mac": (True, True, []),
            "a local route with the Mac excluded": (False, True, []),
        }
        for label, (mac_allowed, local, expected) in cases.items():
            with self.subTest(label):
                if mac_allowed:
                    self.mac_on()
                else:
                    self.mac_off()
                request = self.step(local=local)
                self.assertEqual(self.refusals(request if local else self.only(request, "natedev")), expected)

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

    def test_a_selection_or_a_settings_file_of_the_caller_names_a_machine(self) -> None:
        request = self.step()
        mac, = (item for item in request.constraints.candidates if item.destination.target == "mac")
        other = replace(mac, settings=placement.ExplicitProviderSettings(self.fixture.root / "other.conf"))
        cases: dict[str, tuple[placement.PlacementConstraints, list[str]]] = {
            "a pin selection on route any (offload.py --target)": (
                replace(request.constraints, selection=placement.PinnedHost("mac")),
                [REFUSAL_HEAD + "This run asks for mac, and the caller is the unit verify."]),
            "a Mac-only selection on route any": (
                replace(request.constraints, selection=placement.MacOnlyHost()), [MAC_FACT_REFUSAL]),
            "a candidate with the caller's settings file": (
                replace(request.constraints, candidates=tuple(other if item == mac else item
                                                              for item in request.constraints.candidates)),
                [REFUSAL_HEAD + "This run asks for mac, and the caller is the unit verify."]),
            "the configured candidates": (request.constraints, []),
        }
        for label, (constraints, expected) in cases.items():
            with self.subTest(label):
                self.assertEqual(self.refusals(replace(request, constraints=constraints)), expected)

    def test_a_repeat_send_is_not_refused_after_a_machine_switches_on(self) -> None:
        # K2: the first send passed while the Mac was excluded; the Mac then switches on.
        self.mac_off()
        request = self.step(local=True)
        self.assertEqual(self.refusals(request), [])
        self.assertIn(request.episode, self.fixture.server.placement_requests)
        self.mac_on()
        # K1: the repeat send of the same bytes reads the configuration no more.
        with mock.patch.object(build_targets, "current_fixed_eligibility", wraps=build_targets.current_fixed_eligibility) as read:
            self.assertEqual(self.refusals(request), [])
            self.assertEqual(read.call_count, 0)
            # Changed bytes are a new ask: the rule reads the configuration again. Its local route asks for nothing (List 2760).
            changed = replace(request, constraints=replace(request.constraints, command=("cargo", "nextest", "run", "-p", "portable")))
            self.assertEqual(self.refusals(changed), [])
            self.assertEqual(read.call_count, 1)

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

    def test_a_local_claim_needs_a_configured_repository_and_a_proved_kind(self) -> None:
        # bob 00:54, point 1: the reading that keeps a step on natedev holds only for fields the caller cannot write.
        self.mac_off()
        request = self.step(local=True)
        unproved = REFUSAL_HEAD + "The queue cannot read this step's configuration: {}, and the caller is the unit verify."
        cases: dict[str, tuple[tuple[str, ...], dict[str, Path], list[str]]] = {
            "a configured repository and the kind of the command words": (
                request.constraints.command, {"hana": self.repository}, []),
            "a repository that is not configured": (
                request.constraints.command, {}, [unproved.format("its repository is not a configured repository")]),
            "a kind that the command words do not make": (("cargo", "build"), {"hana": self.repository}, [unproved.format(
                "its command kind test is not the kind of its command words or of the code on its process chain")]),
        }
        for label, (command, checkouts, expected) in cases.items():
            with self.subTest(label):
                self.checkouts.return_value = checkouts
                changed = replace(request, episode=uuid.uuid4().hex,
                                  constraints=replace(request.constraints, command=command))
                self.assertEqual(self.refusals(changed), expected)

    def test_a_kind_that_no_command_words_make_holds_only_under_its_code(self) -> None:
        # bob 00:54, point 1: verify final sends --kind final (phase 41h); /build:hand_made sends its own kind.
        _ = write_config_fixture(self.fixture.root / "mac_test.conf",
                                 f"offload_exclude.hana=final,{placement.HAND_MADE_KIND}\n", template="mac_test")
        request = self.step(local=True)
        caller = 4_200_001
        verify = str(Path.home() / ".claude" / "scripts" / "direct" / "verify.sh")
        hand_made = str(Path.home() / ".claude" / "scripts" / "production" / "hand_made.py")

        def chain(*words: str) -> None:
            proc = self.fixture.proc.path
            write_process(proc, os.getpid(), parent=caller if words else 1, name="python3")
            _ = (proc / str(os.getpid()) / "cmdline").write_bytes(b"python3\0")
            write_process(proc, caller, name="caller")
            _ = (proc / str(caller) / "cmdline").write_bytes("\0".join(words).encode() + b"\0")

        def refused(kind: str) -> list[str]:
            return [REFUSAL_HEAD + "The queue cannot read this step's configuration: its command kind " + kind
                    + " is not the kind of its command words or of the code on its process chain, and the caller is the unit verify."]

        final, run = "final", placement.HAND_MADE_KIND
        cases: dict[str, tuple[str, tuple[str, ...], list[str]]] = {
            "verify final": (final, ("bash", verify, "final"), []),
            "verify final after its session folder": (final, ("bash", verify, "--session-dir", "/tmp/s", "final"), []),
            "verify final after a + in a verb list": (final, ("bash", verify, "test", "+", "final"), []),
            "verify test": (final, ("bash", verify, "test"), refused(final)),
            "no verify call on the chain": (final, (), refused(final)),
            "a hand made run": (run, ("python3", hand_made, "--", "cargo", "run"), []),
            "a hand made kind with no hand made run": (run, ("bash", verify, "test"), refused(run)),
        }
        for label, (kind, words, expected) in cases.items():
            with self.subTest(label):
                chain(*words)
                changed = replace(request, episode=uuid.uuid4().hex, constraints=replace(
                    request.constraints, command_kind=kind, command=("bash", "-c", "true")))
                self.assertEqual(self.refusals(changed), expected)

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
        asks_mac = [REFUSAL_HEAD + "This run asks for mac, and the caller is the unit verify."]

        def command(*words: str) -> wire.PlacementRequest:
            return replace(copy, constraints=replace(copy.constraints, command=words))

        cases: dict[str, tuple[wire.PlacementRequest, list[str]]] = {
            "the copy of the own step": (copy, []),
            "a copy of another run": (replace(copy, run=wire.RunIdentity(run.pid + 1, run.start_time)), asks_mac),
            "a copy that runs another command": (command("cargo", "build"), asks_mac),
            "a copy that runs other tests": (command("cargo", "nextest", "run", "-p", "other"), asks_mac),
            "a copy with no test words": (command("cargo", "nextest", "run"), asks_mac),
            "a copy pinned to another machine": (
                replace(copy, constraints=replace(copy.constraints, selection=placement.PinnedHost("natedev"))),
                [REFUSAL_HEAD + "This run asks for natedev, and the caller is the unit verify."]),
            "a copy of no live step": (replace(copy, purpose=placement.SpeculativeCopy("gone", 0.0)), asks_mac),
        }
        for label, (request, expected) in cases.items():
            with self.subTest(label):
                self.assertEqual(self.refusals(request), expected)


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
        case = ServiceCase(self.enterContext(AdmissionFixture()))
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

    def step(self, run: wire.RunIdentity | wire.NoRun | None = None) -> tuple[wire.PlacementRequest, str]:
        """Send one step with no machine in it; return the request and the service's log."""
        request = self.case.request(names=None)
        request = request if run is None else replace(request, run=run)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(named_refusals(self.case.replies(request)), [])
        return request, stderr.getvalue()

    def test_the_permission_pins_the_next_run_and_its_later_steps(self) -> None:
        until = self.case.fixture.clock.now() + 3600
        self.assertEqual(self.allow(), [wire.MachinePermissionGranted("builds", "mac", until)])
        self.as_showrunner()
        first, written = self.step()
        self.assertIn("producer bob pinned this run of builds to mac: Mac proof for List 2602", written)
        permission = self.case.fixture.server.machine_permissions[str(self.showrunner.id)]
        self.assertEqual(permission.run, first.run, "the first step binds the run")
        self.assertEqual(named_machines.permission_route(permission), target_config.PinnedTarget("mac"))
        _ = self.step(first.run)
        self.assertIn(str(self.showrunner.id), self.case.fixture.server.machine_permissions, "a later step of the same run")
        _, written = self.step(wire.RunIdentity(first.owner.pid + 1, first.owner.start_time))
        self.assertNotIn("pinned", written, "another run of the member is not pinned while the first lives")

    def test_a_tree_write_of_a_member_with_a_permission_stays_on_natedev(self) -> None:
        # The caller is a showrunner, not a producer: the rule reads its permission (bob 16:14, E1 blocker 3).
        _ = self.allow()
        self.as_showrunner()
        fmt = self.case.request(names=None, facts=("tree-write",), command=("cargo", "fmt"))
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(named_refusals(self.case.replies(fmt)), [])
        self.assertNotIn("pinned", stderr.getvalue())
        permission = self.case.fixture.server.machine_permissions[str(self.showrunner.id)]
        self.assertNotIsInstance(permission.run, wire.RunIdentity, "a tree write takes no permission")

    def test_a_local_admission_takes_no_permission(self) -> None:
        _ = self.allow()
        self.as_showrunner()
        peer, other = socket.socketpair()
        with peer, other, redirect_stderr(io.StringIO()), self.case.fixture.server.silent_replies():
            _ = self.case.fixture.server.handle_request(self.case.fixture.request(), service.Connection(peer))
        self.assertIn(str(self.showrunner.id), self.case.fixture.server.machine_permissions,
                      "an admission with no run identity leaves the permission for the run")

    def test_the_permitted_machine_passes_and_another_machine_is_refused(self) -> None:
        _ = self.allow()
        self.as_showrunner()
        with redirect_stderr(io.StringIO()):
            self.assertEqual(named_refusals(self.case.replies(self.case.request(caller_supplied=True, names=("mac",)))), [])
            self.assertEqual(named_refusals(self.case.replies(self.case.request(caller_supplied=True, names=("natedev",)))),
                             [REFUSAL_HEAD + "This run asks for natedev, and the caller is the showrunner builds."
                              + " The queue finds no producer to ask."])

    def test_an_unused_permission_ends_at_its_time(self) -> None:
        _ = self.allow()
        self.case.fixture.clock.advance(3600)
        self.as_showrunner()
        _, written = self.step()
        self.assertNotIn("pinned", written)
        self.assertEqual(self.case.fixture.server.machine_permissions, {})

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
            + "To keep tests off the Mac, use /build:mac block <why>. Tests skip a held Mac. "
            + "/build:status shows the hold. The hold ends at its expiry")])
        refusal, = self.allow(machine="mars")
        self.assertIsInstance(refusal, wire.Refused)
        self.assertTrue(isinstance(refusal, wire.Refused) and refusal.reason.startswith("no machine is named mars"))
        self.assertEqual(self.case.fixture.server.machine_permissions, {})

    def test_a_refused_request_does_not_take_the_permission(self) -> None:
        _ = self.allow()
        self.as_showrunner()
        with redirect_stderr(io.StringIO()):
            refusals = named_refusals(self.case.replies(self.case.request(caller_supplied=True, names=("natedev",))))
        self.assertEqual(len(refusals), 1)
        permission = self.case.fixture.server.machine_permissions[str(self.showrunner.id)]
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
        self.assertIn(str(self.showrunner.id), self.case.fixture.server.machine_permissions)

    def test_a_repeat_send_passes_as_the_first_send_and_takes_no_permission_again(self) -> None:
        # bob 00:54, point 2: the repeat send keeps the pinned route and candidates of the first send.
        _ = self.allow()
        self.as_showrunner()
        first, _ = self.step()
        kept = self.case.fixture.server.placement_requests[first.episode]
        permission = self.case.fixture.server.machine_permissions[str(self.showrunner.id)]
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(named_refusals(self.case.replies(first)), [])
        self.assertNotIn("pinned", stderr.getvalue(), "the repeat send takes no permission")
        self.assertEqual(self.case.fixture.server.machine_permissions[str(self.showrunner.id)], permission)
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
        permission = self.case.fixture.server.machine_permissions[str(self.showrunner.id)]
        self.assertIsInstance(permission.run, wire.NoRun, "the repeat send leaves the permission for the next run")
        saved = self.case.fixture.server.placement_requests[first.episode]
        self.assertEqual((saved.route, saved.constraints.selection, saved.constraints.candidates),
                         (kept.route, kept.constraints.selection, kept.constraints.candidates))

    def test_a_second_permission_is_refused_while_a_live_run_holds_one(self) -> None:
        _ = self.allow()
        self.as_showrunner()
        _ = self.step()
        self.assertEqual(self.allow(machine="natedev"), [wire.Refused(
            "a live run of builds holds a permission for mac until the run ends")])

    def test_a_worker_holds_the_permission_of_its_unit(self) -> None:
        unit = staff.StaffId("unit-id")
        worker = replace(self.showrunner, id=staff.StaffId("worker-id"), kind="worker", parent=staff.ReportsTo(unit))
        self.assertEqual(named_machines.permission_holder(worker), "unit-id")
        self.assertEqual(named_machines.permission_holder(self.showrunner), str(self.showrunner.id))

    def test_the_permission_survives_a_service_restart(self) -> None:
        _ = self.allow()
        self.case.fixture.restart()
        self.as_showrunner()
        _, written = self.step()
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

        with mock.patch.object(service, "send_admission_alert", send), redirect_stderr(io.StringIO()):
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

        with mock.patch.object(service, "send_admission_alert", send), redirect_stderr(io.StringIO()):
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

        with mock.patch.object(service, "send_admission_alert", send), redirect_stderr(io.StringIO()):
            fixture.clock.advance(120)
            authorized = authorize_mac(fixture, request)
            _ = fixture.server.handle_request(wire.ExecutionReport("declined", authorized.assignment, authorized.claim,
                execution_identity.ExecutionEvidenceUnavailable("the Mac declined", fixture.clock.now()),
                placement.AttemptDeclined("the Mac is busy"), placement.DispatchPathSettled()))
        self.assertEqual(fixture.server.machine_permissions, {"unit-id": permission})
        self.assertEqual(sent, [])


class MachineAskTests(unittest.TestCase):
    """List 2760: a run that asks for a machine with no permission waits for its producer's answer."""

    unit: staff.StaffRow = staff_row("unit", "verify", UNIT_SESSION)
    producer: staff.StaffRow = staff_row("producer", "bob", PRODUCER_SESSION)
    line: str = "verify asks for a machine: mac. Waits for producer bob."

    @cached_property
    def sent(self) -> list[tuple[str, str, str, bool]]:
        return []

    @cached_property
    def delivered(self) -> threading.Event:
        return threading.Event()

    @cached_property
    def case(self) -> ServiceCase:
        case = ServiceCase(self.enterContext(AdmissionFixture()))
        case.fixture.member_row = lambda reference: self.unit if reference in ("verify", str(self.unit.id)) else None
        case.fixture.member_producer = lambda member_id: self.producer if member_id == str(self.unit.id) else None
        # The steps ask for no machine through the configuration: the queue's reading is empty.
        _ = self.enterContext(mock.patch.object(build_targets, "current_fixed_eligibility", return_value={}))

        def send(recipient: str, message: str, *, once_key: str = "", urgent: bool = False) -> bool:
            self.sent.append((recipient, message, once_key, urgent))
            self.delivered.set()
            return True

        _ = self.enterContext(mock.patch.object(service, "send_admission_alert", send))
        _ = self.enterContext(redirect_stderr(io.StringIO()))
        return case

    def as_unit(self) -> None:
        self.case.role_for(named_machines.NotProducer("the unit verify", str(self.unit.id)))

    def as_producer(self) -> None:
        self.case.role_for(named_machines.ProducerCaller("bob"))

    def ask(self) -> tuple[wire.PlacementRequest, list[wire.Reply]]:
        self.as_unit()
        request = self.case.request(names=None, asked=("mac",))
        return request, self.case.replies(request)

    def waits(self, request: wire.PlacementRequest) -> list[wire.Reply]:
        return [wire.PlacementWait(request.episode, request.since, 0, (),
                                   wait=wire.PlacementResourceWait(PRODUCER_RESOURCE, self.line))]

    def call(self, request: wire.Request) -> list[wire.Reply]:
        peer, other = socket.socketpair()
        with peer, other:
            return self.case.fixture.server.handle_request(request, service.Connection(peer))

    def refuse(self, member: str = "verify", words: str = "the Mac holds the shots") -> list[wire.Reply]:
        return self.call(wire.MachineRefusalRequest(uuid.uuid4().hex, member, words))

    def test_the_run_waits_and_the_producer_gets_one_urgent_message(self) -> None:
        request, replies = self.ask()
        self.assertEqual(replies, self.waits(request))
        self.assertTrue(self.delivered.wait(TEST_HANG_GUARD_SECS))
        self.assertEqual(self.case.replies(request), self.waits(request), "a resend waits with no second message")
        recipient, message, once_key, urgent = self.sent[0]
        self.assertEqual((len(self.sent), recipient, once_key, urgent), (1, "bob", f"machine-ask-{request.episode}", True))
        self.assertIn(self.line, message)
        self.assertIn("Command: cargo nextest run", message)
        self.assertIn('Allow: admission_client.py allow-machine verify mac --until <time> "<reason>"', message)
        self.assertIn('Refuse: admission_client.py refuse-machine verify "<reason>"', message)

    def test_the_ask_survives_a_service_restart(self) -> None:
        request, _ = self.ask()
        self.case.fixture.restart()
        self.as_unit()
        self.assertEqual(self.case.replies(request), self.waits(request))
        self.assertEqual(list(self.case.fixture.server.machine_asks), [request.episode])

    def test_a_permission_lets_the_next_send_through(self) -> None:
        request, _ = self.ask()
        self.as_producer()
        until = self.case.fixture.clock.now() + 3600
        self.assertEqual(self.call(wire.MachinePermissionRequest(uuid.uuid4().hex, "verify", "mac", until, "proof")),
                         [wire.MachinePermissionGranted("verify", "mac", until)])
        self.as_unit()
        replies = self.case.replies(request)
        self.assertEqual(named_refusals(replies), [])
        self.assertNotIn(self.waits(request)[0], replies)
        self.assertEqual(self.case.fixture.server.machine_asks, {})

    def test_a_refusal_ends_the_waiting_run_with_the_producer_reason(self) -> None:
        request, _ = self.ask()
        self.as_producer()
        self.assertEqual(self.refuse(), [wire.MachineRefused("verify", 1)])
        self.as_unit()
        self.assertEqual(self.case.replies(request), [wire.Refused(
            "producer bob refused the machine for verify: the Mac holds the shots")])
        self.assertEqual((self.case.fixture.server.machine_asks, self.case.fixture.server.machine_refusals), ({}, {}))

    def test_only_a_producer_refuses_and_only_a_waiting_ask(self) -> None:
        self.as_producer()
        self.assertEqual(self.refuse(), [wire.Refused("no waiting run of verify asks for a machine")])
        self.assertEqual(self.refuse(member="nobody"), [wire.Refused("no one staff member is named nobody")])
        self.assertEqual(self.refuse(words=" "), [wire.Refused(
            "a machine refusal needs the staff member and the reason in words")])
        _ = self.ask()
        self.assertEqual(self.refuse(), [wire.Refused(
            "only a producer can refuse a machine; the caller is the unit verify")])

    def test_a_run_that_ends_takes_its_ask_away(self) -> None:
        request, _ = self.ask()
        self.as_producer()
        with mock.patch.object(self.case.fixture.server, "_live", return_value=False):
            self.assertEqual(self.refuse(), [wire.Refused("no waiting run of verify asks for a machine")])
        self.assertEqual(self.case.fixture.server.machine_asks, {})
        self.assertNotIn(request.episode, self.case.fixture.server.machine_refusals)

    def test_a_caller_with_no_producer_keeps_the_refusal(self) -> None:
        self.case.fixture.member_producer = lambda member_id: None
        _, replies = self.ask()
        self.assertEqual(replies, [wire.Refused(REFUSAL_HEAD + "This run asks for mac, and the caller is the unit verify."
                                                + " The queue finds no producer to ask.")])
        self.assertEqual((self.sent, self.case.fixture.server.machine_asks), ([], {}))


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
        taken = fixture.server.machine_permissions["f010-id"]
        self.assertEqual((taken.machine, taken.run), ("natedev", run))
        self.assertEqual(fixture.server.machine_permissions["fastest-id"].machine, "natedev")
        self.assertEqual(taken.until, granted)
        # The live f010 run took its permission more than 60 minutes ago.
        fixture.clock.advance(3600 + 60)
        held = cast(Callable[[str, wire.RunIdentity | wire.NoRun], wire.MachinePermission | None],
                    getattr(fixture.server, "_held_permission"))
        with redirect_stderr(io.StringIO()):
            self.assertEqual(held("f010-id", run), taken, "the live run keeps its pin")
            self.assertIsNone(held("fastest-id", wire.NO_RUN), "an old unused permission ends")
        self.assertIn("f010-id", fixture.server.machine_permissions)
        self.assertNotIn("fastest-id", fixture.server.machine_permissions)
        fixture.restart()
        self.assertEqual(fixture.server.machine_permissions["f010-id"], taken, "the new shape saves and loads")


class AskedFieldTests(unittest.TestCase):
    """List 2760: the asked field alone says whether a run asked for a machine."""

    def test_only_the_asked_field_names_machines(self) -> None:
        case = ServiceCase(self.enterContext(AdmissionFixture()))
        case.role_for(named_machines.NotProducer("the unit natemerge"))
        gate = case.request(names=("claude-aws",), route=target_config.PinnedTarget("claude-aws"))
        self.assertEqual(named_machines.requested_machines(gate), ())
        asked = case.request(names=None, asked=("natedev",))
        self.assertEqual(named_machines.requested_machines(asked), ("natedev",))
        self.assertEqual(named_refusals(case.replies(asked)),
                         [REFUSAL_HEAD + "This run asks for natedev, and the caller is the unit natemerge."])

    def test_the_asked_field_crosses_the_wire_and_an_old_request_reads_as_none(self) -> None:
        fixture = self.enterContext(AdmissionFixture())
        request = readable(placement_request(fixture), fixture.root)
        asked = replace(request, identity=replace(request.identity, asked=wire.AskedMachines(("mac", "natedev"))))
        self.assertEqual(wire.parse_request(wire.encode_request(asked)), asked)
        line = wire.encode_request(request)
        self.assertNotIn('"asked"', line, "a request that asks for nothing keeps the old bytes")
        self.assertEqual(cast(wire.PlacementRequest, wire.parse_request(line)).identity.asked, wire.NO_ASKED_MACHINE)


class RequestFieldTests(unittest.TestCase):
    """List 2760 phase B: the facts, kind, reservation and aws_only fields replace the queue's reads of routes and argv."""

    def test_the_queue_builds_the_route_from_the_asked_and_facts_fields(self) -> None:
        case = ServiceCase(self.enterContext(AdmissionFixture()))
        linux = target_config.LocalRequired(target_config.step_fact_local_reason(frozenset({target_config.StepFact.LINUX_ONLY})))
        producer_pin = target_config.LocalRequired("producer bob: proof")
        cases: dict[str, tuple[wire.PlacementRequest, target_config.StepRoute]] = {
            "no field, a caller's local route": (case.request(names=None, route=target_config.LOCAL_CALLER),
                                                 target_config.ANY_ELIGIBLE_TARGET),
            "linux-only": (case.request(names=None, facts=("linux-only",)), linux),
            "a tree write the command proves": (
                case.request(names=None, facts=("tree-write",), command=("cargo", "fmt")), target_config.WRITES_TREE),
            "a tree write the command does not prove": (
                case.request(names=None, facts=("tree-write",), command=("cargo", "build")), target_config.ANY_ELIGIBLE_TARGET),
            "asked natedev keeps the caller's reason": (
                case.request(names=None, asked=("natedev",), route=producer_pin), producer_pin),
            "asked natedev with no reason": (case.request(names=None, asked=("natedev",)), target_config.LOCAL_CALLER),
            "macos": (case.request(names=None, facts=("macos",)), target_config.MAC_ONLY),
            "asked one other machine": (case.request(names=None, asked=("mac-linux",)), target_config.PinnedTarget("mac-linux")),
            "a gate": (case.request(caller_supplied=True, names=("natedev",), route=target_config.LOCAL_CALLER),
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
