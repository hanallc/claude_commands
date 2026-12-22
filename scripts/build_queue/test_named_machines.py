"""List 845, List 2602: only a producer session can ask the queue for a run on named machines."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field, replace
from functools import cached_property
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import tempfile
from typing import cast, override
import unittest
from unittest import mock
import uuid

from scripts.build_queue import admission_alerts
from scripts.build_queue import admission_client as client
from scripts.build_queue import admission_service as service
from scripts.build_queue import admission_protocol as wire
from scripts.build_queue import admission_records, execution_identity, named_machines, placement
from scripts.build_queue import queue_place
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
        self.assertEqual(chain.role(TOOL_PID), named_machines.ProducerCaller("bob", str(ROWS[PRODUCER_SESSION].id)))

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

    def test_a_detached_run_is_proved_by_its_run_record(self) -> None:
        bob = str(ROWS[PRODUCER_SESSION].id)
        verify = str(ROWS[UNIT_SESSION].id)
        cases: dict[str, tuple[str, int, str, named_machines.CallerRole]] = {
            "a producer run": (bob, SUPERVISOR_PID, "700", named_machines.ProducerCaller("bob", bob)),
            "a unit run": (verify, SUPERVISOR_PID, "700", named_machines.NotProducer(
                "the unit verify", verify, session_id=str(ROWS[UNIT_SESSION].current_session), staff_id=verify)),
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
    """List 2602: a run asks for one machine with a reason, and the producer of its unit answers that run once."""

    showrunner: staff.StaffRow = ROWS[SHOWRUNNER_SESSION]
    producer: staff.StaffRow = ROWS[PRODUCER_SESSION]
    REASON: str = "the test opens a Mac window"

    @cached_property
    def sent(self) -> list[tuple[str, str]]:
        return []

    @cached_property
    def case(self) -> ServiceCase:
        def send(recipient: str, message: str, once_key: str = "", **_options: object) -> bool:
            del once_key
            self.sent.append((recipient, message))
            return self.deliveries.pop(0) if self.deliveries else True

        _ = self.enterContext(mock.patch.object(admission_alerts, "send_admission_alert", send))
        case = ServiceCase(self.enterContext(PlacementFixture()))
        case.fixture.member_row = lambda reference: self.showrunner if reference == str(self.showrunner.id) else None
        case.fixture.member_producer = lambda member_id: self.producer if member_id == str(self.showrunner.id) else None
        # The fixture runs are not parents of the test process; CallerRunTests proves run_on_chain.
        _ = self.enterContext(mock.patch.object(named_machines, "run_on_chain", return_value=True))
        # The steps ask for no machine: the queue's configuration reading is empty.
        _ = self.enterContext(mock.patch.object(build_targets, "current_fixed_eligibility", return_value={}))
        _ = self.enterContext(redirect_stderr(io.StringIO()))
        self.as_showrunner(case)
        return case

    @cached_property
    def deliveries(self) -> list[bool]:
        return []

    @cached_property
    def run_identity(self) -> wire.RunIdentity:
        run = self.case.request(names=None).run
        assert isinstance(run, wire.RunIdentity)
        return run

    def as_showrunner(self, case: ServiceCase | None = None) -> None:
        (case or self.case).role_for(named_machines.NotProducer(
            "the showrunner builds", str(self.showrunner.id), staff_id=str(self.showrunner.id)))

    def send(self, request: wire.Request) -> wire.Reply:
        peer, other = socket.socketpair()
        with peer, other:
            reply, = self.case.fixture.server.handle_request(request, service.Connection(peer))
        return reply

    def ask(self, words: str = REASON) -> wire.RunAsk:
        reply = self.send(wire.RunAskRequest(uuid.uuid4().hex, self.run_identity, words, "verify.sh test hana"))
        assert isinstance(reply, wire.RunAsk), reply
        return reply

    def answer(self, answer: wire.RunAskAllowed | wire.RunAskRefused, *, number: int = 1,
               role: named_machines.CallerRole | None = None) -> wire.Reply:
        self.case.role_for(role or named_machines.ProducerCaller("bob", str(self.producer.id)))
        reply = self.send(wire.RunAskAnswerRequest(uuid.uuid4().hex, number, answer))
        self.as_showrunner()
        return reply

    def delivered(self) -> None:
        for sending in tuple(self.case.fixture.server.run_ask_sends.values()):
            _ = sending.result(TEST_HANG_GUARD_SECS)

    def step(self, run: wire.RunIdentity | None = None, *, facts: tuple[wire.StepFactWord, ...] = (),
             command: tuple[str, ...] | None = None) -> placement.PlacementConstraints:
        request = replace(self.case.request(names=None, facts=facts, command=command), run=run or self.run_identity)
        self.assertEqual(named_refusals(self.case.replies(request)), [])
        return self.case.fixture.server.placement_requests[request.episode].constraints

    def test_the_ask_waits_with_no_row_and_tells_the_producer_once(self) -> None:
        ask = self.ask()
        self.assertEqual((ask.number, ask.member, ask.producer, ask.words, ask.answer),
                         (1, "builds", "bob", self.REASON, wire.RunAskNotAnswered()))
        server = self.case.fixture.server
        self.assertEqual((server.placement_requests, server.waiters, server.run_places, server.reservations), ({}, {}, {}, {}))
        self.delivered()
        self.assertTrue(self.ask().told)
        self.assertEqual(self.ask().number, 1, "the run repeats its ask, it makes no second one")
        self.delivered()
        (recipient, message), = self.sent
        self.assertEqual(recipient, f"staff:{self.producer.id}")
        for text in ("a run of builds", "verify.sh test hana", self.REASON,
                     "answer-run 1 --allow <machine>", 'answer-run 1 --refuse "<words>"'):
            self.assertIn(text, message)

    def test_a_message_that_failed_is_sent_again(self) -> None:
        self.deliveries.append(False)
        _ = self.ask()
        self.delivered()
        self.assertFalse(self.ask().told)
        _ = self.ask()
        self.delivered()
        self.assertTrue(self.ask().told)
        self.assertEqual(len(self.sent), 2)

    def test_the_allowed_machine_takes_each_step_of_that_run_only(self) -> None:
        _ = self.ask()
        self.assertIsInstance(self.answer(wire.RunAskAllowed("mac")), wire.RunAsk)
        for _step in range(2):
            constraints = self.step()
            self.assertEqual(constraints.selection, placement.PinnedHost("mac"))
            self.assertEqual({candidate.destination.target for candidate in constraints.candidates}, {"mac"})
        other = self.step(wire.RunIdentity(self.run_identity.pid + 1, self.run_identity.start_time))
        self.assertNotEqual(other.selection, placement.PinnedHost("mac"), "another run of the unit asks for itself")

    def test_the_allowed_mac_needs_no_other_proof_for_a_macos_step(self) -> None:
        _ = self.ask()
        _ = self.answer(wire.RunAskAllowed("mac"))
        self.assertEqual(self.step(facts=("macos",)).selection, placement.PinnedHost("mac"))

    def test_a_tree_write_of_an_allowed_run_stays_on_natedev(self) -> None:
        _ = self.ask()
        _ = self.answer(wire.RunAskAllowed("mac"))
        constraints = self.step(facts=("tree-write",), command=("cargo", "fmt"))
        self.assertNotEqual(constraints.selection, placement.PinnedHost("mac"))

    def test_a_run_that_waits_for_the_answer_is_not_pinned(self) -> None:
        _ = self.ask()
        self.assertNotEqual(self.step().selection, placement.PinnedHost("mac"))

    def test_only_the_producer_of_the_unit_answers_and_only_once(self) -> None:
        _ = self.ask()
        allow = wire.RunAskAllowed("mac")
        self.assertEqual(self.answer(allow, role=named_machines.NotProducer("the showrunner builds")),
                         wire.Refused("only a producer can answer a run; the caller is the showrunner builds"))
        self.assertEqual(self.answer(allow, role=named_machines.ProducerCaller("dwight", "another-id")),
                         wire.Refused("only producer bob can answer the ask 1 of builds"))
        self.assertEqual(self.answer(allow, number=2), wire.Refused("no live run has the ask 2"))
        self.assertIsInstance(self.answer(allow), wire.RunAsk)
        self.assertEqual(self.answer(wire.RunAskRefused("no")),
                         wire.Refused("the ask 1 of builds has an answer; the first answer stays"))
        self.assertEqual(self.ask().answer, allow)

    def test_an_answer_that_names_no_machine_or_gives_no_words_is_refused(self) -> None:
        _ = self.ask("Mac reserved for the shots")
        unknown = self.answer(wire.RunAskAllowed("mars"))
        self.assertTrue(isinstance(unknown, wire.Refused) and unknown.reason.startswith("no machine is named mars"), unknown)
        self.assertEqual(self.answer(wire.RunAskRefused(" ")), wire.Refused("the refusal needs its reason in words"))
        reserved = self.answer(wire.RunAskAllowed("natedev"))
        self.assertTrue(isinstance(reserved, wire.Refused) and "needs a test that cannot pass on macOS" in reserved.reason, reserved)
        self.assertEqual(self.ask().answer, wire.RunAskNotAnswered())

    def test_the_ask_and_its_answer_survive_a_restart(self) -> None:
        _ = self.ask()
        self.delivered()
        _ = self.ask()
        self.case.fixture.restart()
        self.assertEqual(self.ask().answer, wire.RunAskNotAnswered())
        _ = self.answer(wire.RunAskAllowed("mac"))
        self.case.fixture.restart()
        self.assertEqual(self.ask().answer, wire.RunAskAllowed("mac"))
        self.assertEqual(self.step().selection, placement.PinnedHost("mac"))
        self.assertEqual(len(self.sent), 1, "a restart sends no second message")

    def test_the_ask_ends_with_its_run(self) -> None:
        _ = self.ask()
        server = self.case.fixture.server
        with mock.patch.object(server, "_run_alive", return_value=False):
            self.assertEqual(self.answer(wire.RunAskAllowed("mac")), wire.Refused("no live run has the ask 1"))
            _ = server.run_pass()
        self.assertEqual(server.run_asks, {})

    def test_the_run_keeps_the_place_of_its_start(self) -> None:
        _ = self.ask()
        asked = self.case.fixture.clock.now()
        self.case.fixture.clock.advance(300)
        _ = self.answer(wire.RunAskAllowed("natedev"))
        server = self.case.fixture.server
        with server.silent_replies():
            _ = self.send_all(replace(self.case.fixture.request(), run=self.run_identity, since=self.case.fixture.clock.now()))
        key = admission_records.run_owner(self.run_identity.pid, self.run_identity.start_time)
        self.assertEqual(server.run_places[key].since, asked)

    def send_all(self, request: wire.Request) -> list[wire.Reply]:
        peer, other = socket.socketpair()
        with peer, other:
            return self.case.fixture.server.handle_request(request, service.Connection(peer))

    def test_only_a_run_of_a_unit_with_a_reason_can_ask(self) -> None:
        request = wire.RunAskRequest("r", self.run_identity, self.REASON, "verify.sh test")
        self.case.role_for(named_machines.ProducerCaller("bob", str(self.producer.id)))
        self.assertEqual(self.send(request), wire.Refused("only a run of a unit or a showrunner can ask for one machine"))
        self.as_showrunner()
        self.assertEqual(self.send(replace(request, words=" ")),
                         wire.Refused("the ask for one machine needs the reason in words"))
        with mock.patch.object(named_machines, "run_on_chain", return_value=False):
            self.assertEqual(self.send(request), wire.Refused("the run that asks for one machine is not the caller's run"))
        self.case.fixture.member_producer = lambda member_id: None
        self.assertEqual(self.send(request),
                         wire.Refused("the unit of this run has no producer, so no one can answer the ask"))
        self.assertEqual((self.case.fixture.server.run_asks, self.sent), ({}, []))

    def client_answer(self, *answer: str) -> tuple[client.OneMachine | client.NoMachineAllowed, str]:
        """Ask with the client; the producer answers with the command while the run waits."""
        run = self.run_identity
        waited: list[float] = []

        def reply(seconds: float) -> None:
            if waited:
                return
            waited.append(seconds)
            self.case.role_for(named_machines.ProducerCaller("bob", str(self.producer.id)))
            with redirect_stdout(io.StringIO()):
                self.assertEqual(client.main(["answer-run", "1", *answer]), 0)
            self.as_showrunner()

        lines = io.StringIO()
        with (self.case.fixture.serving(), redirect_stderr(lines), mock.patch.object(client.CLOCK, "sleep", reply),
              mock.patch.dict(os.environ, {"BUILDLOG_RUN": f"{run.pid}:{run.start_time}"})):
            return client.one_machine(self.REASON, "verify.sh test hana"), lines.getvalue()

    def test_the_client_waits_with_one_line_and_returns_the_allowed_machine(self) -> None:
        allowed, lines = self.client_answer("--allow", "mac")
        self.assertEqual(allowed, client.OneMachine("mac", "bob", self.REASON))
        self.assertIn("queue: this run waits for producer bob to allow one machine\n", lines)

    def test_the_client_ends_a_refused_run_with_the_words_of_the_producer(self) -> None:
        refused, _ = self.client_answer("--refuse", "use any machine")
        self.assertEqual(refused, client.NoMachineAllowed(
            "queue: producer bob refused one machine for this run: use any machine", 2))

    def test_a_state_with_old_permissions_loads_without_them(self) -> None:
        fixture = self.case.fixture
        fixture.server.persist()
        path = fixture.state_dir / "state.json"
        state = cast(dict[str, object], json.loads(path.read_text()))
        for key in ("run_asks", "last_run_ask"):
            _ = state.pop(key)
        state["machine_permissions"] = {"unit mac": {
            "kind": "MachinePermission", "member_id": "unit", "member": "f010", "producer": "dwight", "machine": "mac",
            "words": "proof", "until": fixture.clock.now() + 60, "run": {"kind": "NoRun"}}}
        state["pinned_episodes"] = {"episode": "unit mac"}
        _ = path.write_text(json.dumps(state))
        self.assertEqual(service.state_check(fixture.state_dir), 0)
        fixture.restart()
        self.assertEqual(fixture.server.run_asks, {})
        fixture.server.persist()
        self.assertNotIn("machine_permissions", cast(dict[str, object], json.loads(path.read_text())))

    def test_natedev_is_the_local_route(self) -> None:
        self.assertEqual(named_machines.allowed_route("bob", "natedev"),
                         target_config.LocalRequired("producer bob pinned this run to natedev"))

    def test_a_worker_asks_for_its_unit(self) -> None:
        worker = replace(self.showrunner, id=staff.StaffId("worker-id"), kind="worker",
                         parent=staff.ReportsTo(staff.StaffId("unit-id")))
        self.assertEqual(named_machines.member_unit(worker), "unit-id")
        self.assertEqual(named_machines.member_unit(self.showrunner), str(self.showrunner.id))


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
