"""List 845, List 2602: only a producer session can ask the queue for a run on named machines."""
from __future__ import annotations

from contextlib import redirect_stderr
from dataclasses import dataclass, field, replace
from functools import cached_property
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest import mock
import uuid

from scripts.build_queue import admission_service as service
from scripts.build_queue import admission_protocol as wire
from scripts.build_queue import admission_wire
from scripts.build_queue import named_machines, placement
from scripts.build_queue.admission_test_support import AdmissionFixture
from scripts.build_queue.placement_test_support import placement_request
from scripts.build_queue.queue_fixture import write_process
from scripts.build_targets import target_config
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
REFUSAL_HEAD = ("This run may not name a machine; the queue chooses the machine. "
                + "Only a producer can authorize a named machine; ask your producer. ")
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

    def detached(self, owner: str, *, supervisor: int = SUPERVISOR_PID, supervisor_started: str = "700") -> None:
        """A detached run: the supervisor's parent is the user manager, and the tool holds its record path."""
        record = self.sessions.parent / "detached_runs" / "run-1.json"
        record.parent.mkdir(exist_ok=True)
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
        return named_machines.caller_role(pid, proc=self.proc, sessions=self.sessions, member=ROWS.get,
                                          owner=OWNERS.get)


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
        self.assertEqual(chain.role(TOOL_PID), named_machines.NotProducer("the unit verify", str(ROWS[UNIT_SESSION].id)))

    def test_a_showrunner_session_is_not_a_producer(self) -> None:
        chain = self.chain()
        chain.claude(SHOWRUNNER_SESSION)
        write_process(chain.proc, TOOL_PID, parent=CLAUDE_PID, name="python3")
        self.assertEqual(chain.role(TOOL_PID), named_machines.NotProducer(
            "the showrunner builds", str(ROWS[SHOWRUNNER_SESSION].id)))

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
            "a unit run": (verify, SUPERVISOR_PID, "700", named_machines.NotProducer("the unit verify", verify)),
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

    def test_only_this_trees_mac_queue_run_on_the_chain_proves_the_mac_queue_route(self) -> None:
        script = named_machines.MAC_QUEUE_RUN
        other = Path(self.enterContext(tempfile.TemporaryDirectory())) / "scripts" / "mac_test" / "mac_queue_run.py"
        cases: dict[str, tuple[tuple[str, ...], Path | None, bool]] = {
            "the installed script": (("-P", str(script), "--kind", "run"), None, True),
            "a relative path from its folder": (("-I", "mac_queue_run.py"), script.parent, True),
            "an option with its value": (("-X", "importtime", "--", str(script)), None, True),
            "another tree's copy": ((str(other),), None, False),
            "the path as an argument of -c": (("-c", "pass", str(script)), None, False),
            "the path as an argument of -m": (("-m", "scripts.mac_test.mac_queue_run", str(script)), None, False),
            "the path after another script": (("/bin/tool.py", str(script)), None, False),
        }
        for label, (words, cwd, proved) in cases.items():
            with self.subTest(label):
                chain = self.chain()
                chain.python(SHELL_PID, 1, *words, cwd=cwd)
                write_process(chain.proc, TOOL_PID, parent=SHELL_PID, name="python3")
                self.assertEqual(named_machines.runs_mac_queue_run(TOOL_PID, proc=chain.proc), proved)
        with self.subTest("no script on the chain"):
            chain = self.chain()
            write_process(chain.proc, TOOL_PID, parent=1, name="python3")
            self.assertFalse(named_machines.runs_mac_queue_run(TOOL_PID, proc=chain.proc))

    def test_only_the_nightly_service_with_this_trees_mac_queue_run_proves_the_mac_queue_route(self) -> None:
        unit = "/user.slice/user-1000.slice/user@1000.service/app.slice"
        cases = {
            "the nightly timer": (f"{unit}/claude-nightly.service", True, True),
            "a unit session that starts the installed program": (
                f"{unit}/app-agents.slice/run-p1-i2.scope", True, False),
            "a look-alike service name": (f"{unit}/evil-claude-nightly.service", True, False),
            "a scope below the nightly service": (f"{unit}/claude-nightly.service/run-p1-i2.scope", True, False),
            "the nightly service with no mac_queue_run.py": (f"{unit}/claude-nightly.service", False, False),
        }
        for label, (cgroup, script, proved) in cases.items():
            with self.subTest(label):
                chain = self.chain()
                words = (str(named_machines.MAC_QUEUE_RUN),) if script else ("/bin/tool.py",)
                chain.python(SHELL_PID, 1, *words)
                write_process(chain.proc, TOOL_PID, parent=SHELL_PID, name="python3")
                _ = (chain.proc / str(TOOL_PID) / "cgroup").write_text(f"0::{cgroup}\n")
                self.assertEqual(named_machines.nightly_mac_queue_run(TOOL_PID, proc=chain.proc), proved)
        with self.subTest("an unreadable cgroup"):
            chain = self.chain()
            chain.python(TOOL_PID, 1, str(named_machines.MAC_QUEUE_RUN))
            self.assertFalse(named_machines.nightly_mac_queue_run(TOOL_PID, proc=chain.proc))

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
    mac_queue_peers: list[int] = field(default_factory=list)

    def role_for(self, role: named_machines.CallerRole) -> None:
        def read(pid: int) -> named_machines.CallerRole:
            self.peers.append(pid)
            return role

        self.fixture.caller_role = read

    def mac_queue_caller(self, proved: bool) -> None:
        def read(pid: int) -> bool:
            self.mac_queue_peers.append(pid)
            return proved

        self.fixture.mac_queue_caller = read

    def request(self, *, caller_supplied: bool = False,
                route: target_config.StepRoute = target_config.ANY_ELIGIBLE_TARGET,
                names: tuple[str, ...] | None = ("natedev", "mac-linux")) -> wire.PlacementRequest:
        request = placement_request(self.fixture)
        targets = None if names is None else placement.GateTargets(names, (), caller_supplied)
        return replace(request, identity=replace(request.identity, gate_targets=targets), route=route)

    def replies(self, request: wire.PlacementRequest) -> list[wire.Reply]:
        peer, other = socket.socketpair()
        with peer, other:
            return self.fixture.server.handle_request(request, service.Connection(peer))


def named_refusals(replies: list[wire.Reply]) -> list[str]:
    return [reply.reason for reply in replies if isinstance(reply, wire.Refused) and "may not name a machine" in reply.reason]


class NamedMachineServiceTests(unittest.TestCase):
    def service(self) -> ServiceCase:
        return ServiceCase(self.enterContext(AdmissionFixture()))

    def test_a_unit_that_names_machines_is_refused_with_one_line(self) -> None:
        case = self.service()
        case.role_for(named_machines.NotProducer("the unit verify"))
        self.assertEqual(case.replies(case.request(caller_supplied=True)), [wire.Refused(
            REFUSAL_HEAD
            + "This run names natedev, mac-linux, and the caller is the unit verify.")])
        self.assertEqual(case.peers, [os.getpid()])

    def test_a_verify_target_pin_is_a_named_machine(self) -> None:
        case = self.service()
        case.role_for(named_machines.NotProducer("a Codex worker"))
        request = case.request(names=None, route=target_config.PinnedTarget("mac-linux"))
        self.assertEqual(case.replies(request), [wire.Refused(
            REFUSAL_HEAD
            + "This run names mac-linux, and the caller is a Codex worker.")])

    def test_the_mac_queue_route_passes_only_from_mac_queue_run(self) -> None:
        mac_queue = target_config.step_route(local=False, mac_only=False, target="mac", writes_tree=False, mac_queue=True)
        self.assertIsInstance(mac_queue, target_config.MacQueueRoute)
        verify_pin = target_config.step_route(local=False, mac_only=False, target="mac", writes_tree=False)
        refused = [wire.Refused(
            REFUSAL_HEAD
            + "This run names mac, and the caller is the unit verify.")]
        with self.subTest("the nightly Mac sweep: mac_queue_run.py on the chain, no Claude session"):
            case = self.service()
            case.role_for(named_machines.NotProducer("no Claude session on its process chain"))
            case.mac_queue_caller(True)
            request = case.request(names=None, route=mac_queue)
            # The wire keeps the mark, so the service reads the same route.
            self.assertEqual(admission_wire.parse_request(admission_wire.encode_request(request)), request)
            self.assertEqual(named_refusals(case.replies(request)), [])
            self.assertEqual(case.mac_queue_peers, [os.getpid()])
            self.assertEqual(case.peers, [])
        with self.subTest("a unit that sets --mac-queue by hand"):
            case = self.service()
            case.role_for(named_machines.NotProducer("the unit verify"))
            case.mac_queue_caller(False)
            self.assertEqual(case.replies(case.request(names=None, route=mac_queue)), refused)
            self.assertEqual(case.peers, [os.getpid()])
        with self.subTest("verify.sh --target mac from a unit"):
            case = self.service()
            case.role_for(named_machines.NotProducer("the unit verify"))
            case.mac_queue_caller(True)
            self.assertEqual(case.replies(case.request(names=None, route=verify_pin)), refused)
            self.assertEqual(case.mac_queue_peers, [])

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


class MachinePermissionTests(unittest.TestCase):
    """List 2602: a producer lets the next run of one staff member name machines."""

    showrunner: staff.StaffRow = staff_row("showrunner", "builds", SHOWRUNNER_SESSION)

    @cached_property
    def case(self) -> ServiceCase:
        case = ServiceCase(self.enterContext(AdmissionFixture()))
        case.fixture.member_row = lambda reference: self.showrunner if reference == "builds" else None
        path = case.fixture.root / "build_admission.conf"
        _ = path.write_text(path.read_text() + "# whole: 1..1440\nnamed_machine_permission.unused_minutes=60\n")
        case.fixture.restart()
        return case

    def allow(self, member: str = "builds", machines: tuple[str, ...] = ("mac",),
              words: str = "Mac proof for List 2602") -> list[wire.Reply]:
        self.case.role_for(named_machines.ProducerCaller("bob"))
        peer, other = socket.socketpair()
        with peer, other:
            return self.case.fixture.server.handle_request(
                wire.MachinePermissionRequest(uuid.uuid4().hex, member, machines, words), service.Connection(peer))

    def as_showrunner(self) -> None:
        self.case.role_for(named_machines.NotProducer("the showrunner builds", str(self.showrunner.id)))

    def mac_request(self, run: wire.RunIdentity | wire.NoRun | None = None) -> wire.PlacementRequest:
        request = self.case.request(caller_supplied=True, names=("mac",))
        return request if run is None else replace(request, run=run)

    def test_a_showrunner_run_with_permission_is_admitted_and_its_later_steps_keep_it(self) -> None:
        self.assertEqual(self.allow(), [wire.MachinePermissionGranted("builds", ("mac",), self.case.fixture.clock.now() + 3600)])
        self.as_showrunner()
        first = self.mac_request()
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(named_refusals(self.case.replies(first)), [])
        written = stderr.getvalue()
        self.assertIn("admitted: builds names mac; producer bob allowed this run: Mac proof for List 2602", written)
        self.assertEqual(named_refusals(self.case.replies(self.mac_request(first.run))), [], "a later step of the same run")
        refusal, = named_refusals(self.case.replies(self.mac_request()))
        self.assertTrue(refusal.startswith(REFUSAL_HEAD))

    def test_the_permission_covers_only_the_machines_it_names(self) -> None:
        _ = self.allow()
        self.as_showrunner()
        self.assertEqual(len(named_refusals(self.case.replies(self.case.request(caller_supplied=True)))), 1)

    def test_an_unused_permission_ends_after_the_configured_minutes(self) -> None:
        _ = self.allow()
        self.case.fixture.clock.advance(3600)
        self.as_showrunner()
        self.assertEqual(len(named_refusals(self.case.replies(self.mac_request()))), 1)
        self.assertEqual(self.case.fixture.server.machine_permissions, {})

    def test_only_a_producer_gives_a_permission_to_a_known_member(self) -> None:
        peer, other = socket.socketpair()
        with peer, other:
            self.as_showrunner()
            self.assertEqual(self.case.fixture.server.handle_request(
                wire.MachinePermissionRequest("r", "builds", ("mac",), "proof"), service.Connection(peer)),
                [wire.Refused("only a producer can give a machine permission; the caller is the showrunner builds")])
        self.assertEqual(self.allow(member="nobody"), [wire.Refused("no staff member is named nobody")])
        self.assertEqual(self.allow(words=" "), [wire.Refused(
            "a machine permission needs a staff member, at least one machine and the reason in words")])
        self.assertEqual(self.case.fixture.server.machine_permissions, {})

    def test_the_permission_survives_a_service_restart(self) -> None:
        _ = self.allow()
        self.case.fixture.restart()
        self.as_showrunner()
        self.assertEqual(named_refusals(self.case.replies(self.mac_request())), [])


if __name__ == "__main__":
    _ = unittest.main()
