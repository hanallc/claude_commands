"""List 845, List 2602, L3033: only a producer can send a run to a named machine."""
from __future__ import annotations

from contextlib import redirect_stderr
from dataclasses import dataclass, field, replace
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

from scripts.build_queue import admission_alerts
from scripts.build_queue import admission_records as records
from scripts.build_queue import admission_client as client
from scripts.build_queue import admission_service as service
from scripts.build_queue import admission_protocol as wire
from scripts.build_queue import execution_identity, named_machines, placement
from scripts.build_queue.admission_test_support import AdmissionFixture
from scripts.build_queue.admission_wire import NAMED_MACHINES_RULE
from scripts.build_queue.placement_test_support import PlacementFixture, authorize_mac, placement_request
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
        request = needs(placement_request(self.fixture), "macos")
        assert isinstance(request.run, wire.RunIdentity)
        # The producer allowed the Mac for this run (L3033).
        self.fixture.server.machine_permissions[records.run_owner(request.run.pid, request.run.start_time)] = (
            wire.MachinePermission(str(showrunner.id), "builds", "bob", "mac", "Mac proof", run=request.run))
        case.role_for(named_machines.NotProducer("the showrunner builds", str(showrunner.id)))
        with redirect_stderr(io.StringIO()):
            self.assertEqual(named_refusals(case.replies(request)), [])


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


class RunAskTests(unittest.TestCase):
    """L3033: a run asks its producer for one machine and waits outside the queue; the producer allows or refuses."""

    showrunner: staff.StaffRow = staff_row("showrunner", "builds", SHOWRUNNER_SESSION)
    producer: staff.StaffRow = staff_row("producer", "bob", PRODUCER_SESSION)
    words: str = "Mac proof for L3033"

    @cached_property
    def case(self) -> ServiceCase:
        case = ServiceCase(self.enterContext(PlacementFixture()))
        case.fixture.member_row = lambda reference: self.showrunner if reference in ("builds", str(self.showrunner.id)) else None
        case.fixture.member_producer = lambda member_id: self.producer if member_id == str(self.showrunner.id) else None
        # The steps ask for no machine: the queue's configuration reading is empty.
        _ = self.enterContext(mock.patch.object(build_targets, "current_fixed_eligibility", return_value={}))
        _ = self.enterContext(mock.patch.object(admission_alerts, "send_admission_alert", self.record_message))
        return case

    @cached_property
    def messages(self) -> list[tuple[str, str]]:
        return []

    @cached_property
    def delivered(self) -> threading.Event:
        return threading.Event()

    def record_message(self, recipient: str, message: str, *, once_key: str = "", urgent: bool = False) -> bool:
        del once_key, urgent
        self.messages.append((recipient, message))
        self.delivered.set()
        return True

    @cached_property
    def asking_run(self) -> wire.RunIdentity:
        run = self.case.request(names=None).run
        assert isinstance(run, wire.RunIdentity)
        return run

    def handle(self, request: wire.Request) -> wire.Reply:
        peer, other = socket.socketpair()
        with peer, other, redirect_stderr(io.StringIO()):
            reply, = self.case.fixture.server.handle_request(request, service.Connection(peer))
        return reply

    def ask(self, run: wire.RunIdentity | None = None, words: str | None = None) -> wire.Reply:
        self.case.role_for(named_machines.NotProducer("the showrunner builds", str(self.showrunner.id)))
        return self.handle(wire.RunAskRequest(uuid.uuid4().hex, run or self.asking_run, self.words if words is None else words))

    def answer(self, ask: str, answer: wire.AskAllow | wire.AskRefuse, producer: str = "bob") -> wire.Reply:
        self.case.role_for(named_machines.ProducerCaller(producer))
        return self.handle(wire.RunAskAnswer(uuid.uuid4().hex, ask, answer))

    def waiting(self) -> wire.RunAskWaiting:
        reply = self.ask()
        assert isinstance(reply, wire.RunAskWaiting), reply
        return reply

    def allowed(self, machine: str = "mac") -> wire.MachinePin:
        self.assertEqual(self.answer(self.waiting().ask, wire.AskAllow(machine)), wire.Ok())
        pin = self.ask()
        assert isinstance(pin, wire.MachinePin), pin
        return pin

    def step(self, run: wire.RunIdentity | wire.NoRun | None = None, *, facts: tuple[wire.StepFactWord, ...] = (),
             command: tuple[str, ...] | None = None) -> wire.PlacementRequest:
        """Send one step of the run with no machine in it; return the request that the queue saved."""
        self.case.role_for(named_machines.NotProducer("the showrunner builds", str(self.showrunner.id)))
        request = self.case.request(names=None, facts=facts, command=command)
        request = replace(request, run=self.asking_run if run is None else run, episode=uuid.uuid4().hex)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(named_refusals(self.case.replies(request)), [])
        return self.case.fixture.server.placement_requests[request.episode]

    def test_a_run_asks_once_and_waits_outside_the_queue(self) -> None:
        first = self.waiting()
        self.assertEqual(first.producer, "bob")
        self.assertTrue(self.delivered.wait(TEST_HANG_GUARD_SECS))
        recipient, message = self.messages[0]
        self.assertEqual(recipient, "bob")
        self.assertIn(self.words, message)
        self.assertIn(first.ask, message)
        self.assertEqual(self.ask(), first, "a repeat ask of the same run waits on the same ask")
        self.assertEqual(len(self.messages), 1, "the producer gets one message")
        self.assertEqual(self.case.fixture.server.placement_requests, {}, "the run is not in the queue")

    def test_an_allowed_run_gets_its_machine_and_its_steps_go_there(self) -> None:
        self.assertEqual(self.allowed(), wire.MachinePin("mac", "bob", self.words))
        self.assertEqual(self.case.fixture.server.run_asks, {})
        saved = self.step().constraints
        self.assertEqual(saved.selection, placement.PinnedHost("mac"))
        self.assertTrue(saved.candidates)
        self.assertEqual({candidate.destination.target for candidate in saved.candidates}, {"mac"})
        self.assertEqual(self.step().constraints.selection, placement.PinnedHost("mac"), "a later step of the same run")
        other = self.step(wire.RunIdentity(self.asking_run.pid + 1, self.asking_run.start_time))
        self.assertNotEqual(other.constraints.selection, placement.PinnedHost("mac"), "another run is not pinned")

    def test_a_permission_for_one_run_sends_no_other_run_of_the_member_to_that_machine(self) -> None:
        """L3069: an unused permission once sent each new run of the member to the Mac, natedev runs too."""
        def routes(run: wire.RunIdentity) -> tuple[object, set[str]]:
            saved = self.step(run).constraints
            return saved.selection, {candidate.destination.target for candidate in saved.candidates}

        runs = (wire.RunIdentity(self.asking_run.pid + 1, self.asking_run.start_time),
                wire.RunIdentity(self.asking_run.pid + 2, self.asking_run.start_time + "1"))
        before = [routes(run) for run in runs]
        _ = self.allowed()
        server = self.case.fixture.server
        held = dict(server.machine_permissions)
        for run, unpinned in zip(runs, before, strict=True):
            self.assertNotEqual(unpinned[0], placement.PinnedHost("mac"), run)
            self.assertEqual(routes(run), unpinned, run)
        self.assertEqual(server.machine_permissions, held, "the other runs leave the permission with its own run")
        self.assertEqual(self.step().constraints.selection, placement.PinnedHost("mac"), "the run that holds it")

    def test_a_refused_run_reads_one_line_and_the_ask_ends(self) -> None:
        ask = self.waiting().ask
        self.assertEqual(self.answer(ask, wire.AskRefuse("the Mac runs the shots")), wire.Ok())
        self.assertEqual(self.ask(), wire.Refused(service.run_ask_refusal(wire.AskRefused("bob", "the Mac runs the shots"))))
        self.assertEqual(self.case.fixture.server.run_asks, {})
        self.assertEqual(self.case.fixture.server.machine_permissions, {})

    def test_only_the_run_producer_answers_with_a_known_machine(self) -> None:
        ask = self.waiting().ask
        self.case.role_for(named_machines.NotProducer("the showrunner builds", str(self.showrunner.id)))
        self.assertEqual(self.handle(wire.RunAskAnswer("r", ask, wire.AskAllow("mac"))),
                         wire.Refused("only a producer can answer a run ask; the caller is the showrunner builds"))
        self.assertEqual(self.answer(ask, wire.AskAllow("mac"), producer="dwight"),
                         wire.Refused("the ask of builds goes to producer bob"))
        self.assertEqual(self.answer("nothing", wire.AskAllow("mac")), wire.Refused("no run waits with the ask nothing"))
        self.assertEqual(self.answer(ask, wire.AskRefuse(" ")), wire.Refused("a refusal needs the reason in words"))
        refusal = self.answer(ask, wire.AskAllow("mars"))
        self.assertTrue(isinstance(refusal, wire.Refused) and refusal.reason.startswith("no machine is named mars"), refusal)
        self.assertEqual(self.case.fixture.server.machine_permissions, {})
        self.assertIn(ask, self.case.fixture.server.run_asks, "a refused answer leaves the run waiting")

    def test_natedev_needs_a_test_that_cannot_pass_on_macos(self) -> None:
        ask = self.ask(words="Mac reserved for the shots")
        assert isinstance(ask, wire.RunAskWaiting)
        self.assertEqual(self.answer(ask.ask, wire.AskAllow("natedev")), wire.Refused(
            'a natedev run needs a test that cannot pass on macOS ("Mac reserved for the shots"). '
            + "To keep tests off the Mac, use /build:mac block <why>. Tests skip a held Mac. "
            + "/build:status shows the hold. The hold ends at its expiry"))

    def test_an_ask_needs_words_and_a_member_with_a_producer(self) -> None:
        self.assertEqual(self.ask(words=" "), wire.Refused("a run ask needs the reason in words"))
        self.case.role_for(named_machines.ProducerCaller("bob"))
        self.assertEqual(self.handle(wire.RunAskRequest("r", self.asking_run, self.words)),
                         wire.Refused("bob is a producer and needs no run ask"))
        self.case.role_for(named_machines.NotProducer("an unknown caller"))
        self.assertEqual(self.handle(wire.RunAskRequest("r", self.asking_run, self.words)),
                         wire.Refused("no producer can answer this run ask: the caller is an unknown caller"))
        self.case.fixture.member_producer = lambda member_id: None
        self.assertEqual(self.ask(), wire.Refused("builds has no producer to answer the ask"))
        self.assertEqual(self.case.fixture.server.run_asks, {})

    def test_an_ask_and_a_permission_end_with_their_run(self) -> None:
        ask = self.waiting().ask
        server = self.case.fixture.server
        with mock.patch.object(server, "_run_alive", return_value=False):
            self.assertEqual(self.answer(ask, wire.AskAllow("mac")), wire.Refused(f"no run waits with the ask {ask}"))
        _ = self.allowed()
        with mock.patch.object(server, "_run_alive", return_value=False), redirect_stderr(io.StringIO()):
            held = cast(Callable[[wire.PlacementRequest], wire.MachinePermission | None], getattr(server, "_held_permission"))
            self.assertIsNone(held(replace(self.case.request(names=None), run=self.asking_run)))
        self.assertEqual(server.machine_permissions, {})

    def test_the_ask_and_the_permission_survive_a_service_restart(self) -> None:
        ask = self.waiting().ask
        self.case.fixture.restart()
        self.assertIn(ask, self.case.fixture.server.run_asks)
        self.assertEqual(self.answer(ask, wire.AskAllow("mac")), wire.Ok())
        self.case.fixture.restart()
        self.assertEqual(self.step().constraints.selection, placement.PinnedHost("mac"))

    def test_a_tree_write_of_an_allowed_run_stays_on_natedev(self) -> None:
        _ = self.allowed()
        fmt = self.step(facts=("tree-write",), command=("cargo", "fmt"))
        self.assertNotEqual(fmt.constraints.selection, placement.PinnedHost("mac"))

    def test_a_repeat_send_of_a_step_from_before_the_answer_keeps_its_first_route(self) -> None:
        # bob 00:54, point 2: a permission given after the first send changes nothing for a repeat send of its bytes.
        request = replace(self.case.request(names=None), run=self.asking_run)
        self.case.role_for(named_machines.NotProducer("the showrunner builds", str(self.showrunner.id)))
        with redirect_stderr(io.StringIO()):
            _ = self.case.replies(request)
        kept = self.case.fixture.server.placement_requests[request.episode]
        _ = self.allowed()
        self.case.role_for(named_machines.NotProducer("the showrunner builds", str(self.showrunner.id)))
        with redirect_stderr(io.StringIO()):
            self.assertEqual(named_refusals(self.case.replies(request)), [])
        saved = self.case.fixture.server.placement_requests[request.episode]
        self.assertEqual((saved.route, saved.constraints.selection, saved.constraints.candidates),
                         (kept.route, kept.constraints.selection, kept.constraints.candidates))

    def test_the_client_waits_for_the_answer_and_returns_the_machine(self) -> None:
        ask = self.waiting().ask
        self.assertEqual(self.answer(ask, wire.AskAllow("mac")), wire.Ok())
        self.case.role_for(named_machines.NotProducer("the showrunner builds", str(self.showrunner.id)))
        with self.case.fixture.serving(), redirect_stderr(io.StringIO()):
            self.assertEqual(client.ask_for_run(self.asking_run, self.words), wire.MachinePin("mac", "bob", self.words))

    def test_natedev_is_the_local_route(self) -> None:
        permission = wire.MachinePermission("1", "builds", "bob", "natedev", "proof")
        self.assertEqual(named_machines.permission_route(permission),
                         target_config.LocalRequired("producer bob pinned this run to natedev"))

    def test_a_worker_holds_the_permission_of_its_unit(self) -> None:
        unit = staff.StaffId("unit-id")
        worker = replace(self.showrunner, id=staff.StaffId("worker-id"), kind="worker", parent=staff.ReportsTo(unit))
        self.assertEqual(named_machines.permission_holder(worker), "unit-id")
        self.assertEqual(named_machines.permission_holder(self.showrunner), str(self.showrunner.id))


if __name__ == "__main__":
    _ = unittest.main()

class OldPermissionLoadTests(unittest.TestCase):
    """L3033: a next-run permission saved before the run ask ends at load; a permission that a live run holds stays."""

    def test_an_unused_old_permission_ends_and_a_taken_one_keeps_its_run(self) -> None:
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
        key = records.run_owner(run.pid, run.start_time)
        self.assertEqual(list(fixture.server.machine_permissions), [key], "the unused permission ends")
        taken = fixture.server.machine_permissions[key]
        self.assertEqual((taken.machine, taken.run), ("natedev", run))
        fixture.restart()
        self.assertEqual(fixture.server.machine_permissions[key], taken, "the new shape saves and loads")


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
