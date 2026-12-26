"""One private admission server, fake clock and fault boundary for service tests."""
from __future__ import annotations

from scripts.build_queue import admission_state
from scripts.lib.fsync_test_support import fsync_skipped
from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.lib.helper_tree_test_support import FIXTURE_OWNER
from scripts.lib import cancellation, test_phase

from scripts.build_queue import admission_alerts
from scripts.build_queue.queue_fixture import write_memory_config
from scripts.production.staff_test_support import duty_holder_fixture

from collections import Counter
from collections.abc import Callable, Generator, Iterable, Mapping, MutableMapping
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
from datetime import UTC, datetime
from dataclasses import dataclass, replace
import errno
import math
import os
import json
import re
from pathlib import Path
import select
from selectors import EVENT_READ, EVENT_WRITE
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest import mock
from typing import ClassVar, cast, override

from scripts.lint import memory_admit as gate

from scripts.lint.memory_test_support import (
    admission_policy_fixture, fake_memory_readings, gate_isolation_environment, write_config_fixture, write_pressure_reading,
)
from scripts.build_queue import admission_protocol as wire, approved_moves
from scripts.build_queue import admission_records as records
from scripts.build_queue import named_machines
from scripts.build_queue import admission_service as service
from scripts.build_queue import placement, queue_snapshot
from scripts.production import duty_alert, staff
from scripts.mac_test import claim_state
from scripts.build_hold.owning_session import NoOwningSession, OwningSession
from scripts.build_queue.queue_fixture import blocking_slot, fixture_reservation, write_process, write_scope
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS, LauncherHangGuard
from scripts.lib.socket_test_support import shared_socket_directory

NOW = datetime(2026, 10, 31, 12, tzinfo=UTC).timestamp()
GIB = records.GIB
# The fixture holder of the build reading alert duty.
READING_ALERT_HOLDER = duty_alert.Recipient(staff.StaffId(str(uuid.UUID(int=303))))
DEFAULT_WIDTH = records.RequestedTestWidth(8)
DEFAULT_CALL = test_phase.CallRecord("call-1")
WORDS_APPROVAL = approved_moves.WordsApproval()
FIXTURE_POLICY = admission_policy_fixture()
# run_once wakes for each scheduled pass and each socket, eventfd or watch event, and loop_turn
# wakes it for a test thread. This cap only bounds an idle turn.
SERVING_POLL_SECONDS = 1.0


class FakeClock:
    def __init__(self) -> None:
        self.epoch: float = NOW
        self.elapsed: float = 0.0
        self.sleeps: list[float] = []
        self.on_sleep: Callable[[float], None] = lambda _seconds: None

    def now(self) -> float:
        return self.epoch

    def monotonic(self) -> float:
        return self.elapsed

    def advance(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("fake time cannot move backwards")
        self.epoch += seconds
        self.elapsed += seconds

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.advance(seconds)
        self.on_sleep(seconds)


class InjectedCrash(RuntimeError):
    """A test stops the loop at a persistence boundary."""


class Faults:
    def __init__(self) -> None:
        self.stage: str = ""
        self.seen: list[str] = []

    def __call__(self, stage: str) -> None:
        self.seen.append(stage)
        if stage == self.stage:
            self.stage = ""
            raise InjectedCrash(stage)


class ScopeEvents:
    """Inject kernfs wakeups while keeping real owner and socket epoll events."""
    def __init__(self, epoll: select.epoll) -> None:
        self.epoll: select.epoll = epoll
        self.scopes: set[int] = set()
        self.registered: list[int] = []
        self.unregistered: list[int] = []
        self.events: list[tuple[int, int]] = []

    def register(self, descriptor: int, events: int) -> None:
        if events & select.EPOLLPRI:
            self.scopes.add(descriptor)
            self.registered.append(descriptor)
        else:
            self.epoll.register(descriptor, events)

    def unregister(self, descriptor: int) -> None:
        if descriptor in self.scopes:
            self.scopes.remove(descriptor)
            self.unregistered.append(descriptor)
        else:
            self.epoll.unregister(descriptor)

    def modify(self, descriptor: int, events: int) -> None:
        self.epoll.modify(descriptor, events)

    def poll(self, timeout: float = 0) -> list[tuple[int, int]]:
        events, self.events = self.events, []
        return self.epoll.poll(timeout) + events


class ObservedAdmissionServer(service.AdmissionServer):
    """Expose loop instrumentation only at the shared test fixture boundary."""

    _source_path_cache: ClassVar[tuple[Path, int, set[Path]]] = (Path(), -1, set())

    def __init__(self, state_dir: Path, clock: service.Clock, readings: service.Readings,
                 proc: service.Proc, *, fault: Callable[[str], None], socket_path: Path,
                 check_access: Callable[[str], None], before_admission: Callable[[], None],
                 host_probe: Callable[[placement.HostEvidenceKey], placement.HostEvidence] | None = None,
                 job_start_reader: Callable[[wire.Owner], records.CiJobStart] | None = None,
                 caller_role: Callable[[int], named_machines.CallerRole] | None = None,
                 member_row: Callable[[str], staff.StaffRow | None] | None = None,
                 member_producer: Callable[[str], staff.StaffRow | None] | None = None,
                 step_candidates: service.StepCandidates | None = None,
                 gate_request: service.GateRequestMaker | None = None) -> None:
        self.check_access: Callable[[str], None] = check_access
        self.before_admission: Callable[[], None] = before_admission
        self.wake_lock: threading.Lock = threading.Lock()
        # A test that reads the state files sees the last pass. A test of the write interval turns this off.
        self.writes_files_each_pass: bool = True
        super().__init__(state_dir, clock, readings, proc, fault=fault, socket_path=socket_path, host_probe=host_probe,
                         job_start_reader=job_start_reader, caller_role=caller_role,
                         member_row=member_row, member_producer=member_producer,
                         step_candidates=step_candidates,
                         gate_request=gate_request)

    @override
    def close(self) -> None:
        with self.wake_lock:
            super().close()

    @override
    def _snapshot_interval(self) -> float:
        return 0.0 if self.writes_files_each_pass else super()._snapshot_interval()

    @staticmethod
    def _fixture_pin(connection: service.Connection | service.NoConnection) -> wire.MachinePin | None:
        """The pin in the caller's FIXTURE_MACHINE_PIN, or None when the caller sets none (List 2602)."""
        from scripts.direct.verify_machine_pin_test_support import PIN_ENVIRONMENT

        if not isinstance(connection, service.Connection):
            return None
        pid = struct.unpack("3i", connection.socket.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
        prefix = f"{PIN_ENVIRONMENT}=".encode()
        with suppress(OSError):
            for entry in (Path("/proc") / str(pid) / "environ").read_bytes().split(b"\0"):
                if entry.startswith(prefix):
                    machine, _, rest = entry[len(prefix):].decode().partition("\t")
                    producer, _, words = rest.partition("\t")
                    return wire.MachinePin(machine, producer, words)
        return None

    @override
    def _machine_pin(self, request: wire.MachinePinRequest, connection: service.Connection | service.NoConnection
                     ) -> wire.MachinePin:
        """A test's verify call gets the pin of its FIXTURE_MACHINE_PIN; verify.sh reads no pin variable (List 2602)."""
        pin = self._fixture_pin(connection)
        return pin if pin is not None else super()._machine_pin(request, connection)

    @override
    def _machine_rule(self, request: wire.Request, connection: service.Connection | service.NoConnection
                      ) -> wire.Request | wire.Refused | wire.PlacementWait:
        """A test's FIXTURE_MACHINE_PIN pins its steps as a producer's permission does (L2602 part a).

        No caller word names a machine, so the fixture queue applies the pin that the test set. verify.sh sends
        the macos fact for a Mac pin, so the queue's own rule routes it.
        """
        pin = self._fixture_pin(connection)
        ruled = super()._machine_rule(request, connection)
        if (pin is None or not pin.machine or pin.machine == "mac" or not isinstance(ruled, wire.PlacementRequest)
                or named_machines.writes_tree(ruled)):
            return ruled
        permission = wire.MachinePermission("fixture", "fixture", pin.producer, pin.machine, pin.words, float("inf"))
        pinned = named_machines.pinned_request(self.permitted_candidates(ruled, permission), permission)
        return ruled if isinstance(pinned, wire.Refused) else pinned

    def wake_loop(self) -> None:
        with self.wake_lock:
            if not self.closed:
                os.eventfd_write(self.alert_events, 1)

    @override
    def _source_paths(self) -> set[Path]:
        key = (self.source_root, len(sys.modules))
        root, module_count, paths = ObservedAdmissionServer._source_path_cache
        if (root, module_count) == key:
            return set(paths)
        paths = super()._source_paths()
        ObservedAdmissionServer._source_path_cache = (*key, set(paths))
        return paths

    @override
    def persist(self, *, before_reload: bool = False) -> None:
        self.check_access("persist")
        super().persist(before_reload=before_reload)

    @override
    def run_pass(self) -> gate.PassResult | gate.UnusableAdmissionConfiguration:
        self.check_access("run_pass")
        return super().run_pass()

    @staticmethod
    def reply_filter(reply: wire.Reply) -> wire.Reply:
        return reply

    @staticmethod
    def line_filter(line: str) -> str:
        return line

    @override
    def _send(self, connection: service.Connection, reply: wire.Reply) -> None:
        queued = len(connection.sending)
        super()._send(connection, self.reply_filter(reply))
        connection.sending = connection.sending[:queued] + self.line_filter(
            connection.sending[queued:].decode()).encode()

    @override
    def handle_request(self, request: wire.Request,
                       connection: service.Connection | service.NoConnection = service.NO_CONNECTION) -> list[wire.Reply]:
        self.check_access("handle_request")
        if isinstance(request, wire.PlacementRequest) and isinstance(self.proc, TestProcesses):
            self.before_admission()
            self.proc.register(wire.Owner(request.owner.pid, request.owner.start_time))
            if isinstance(request.run, wire.RunIdentity):
                self.proc.register(wire.Owner(request.run.pid, request.run.start_time))
        if isinstance(request, (wire.AdmitRequest, wire.ServiceEstimateRequest, wire.LaunchRequest)):
            self.before_admission()
            if isinstance(self.proc, TestProcesses):
                self.proc.register(request.owner)
        return super().handle_request(request, connection)

    def caller_live(self, scenery: set[str]) -> bool:
        """Use the service lifetime rules for caller reservations, waiters, and slots."""
        for record in self.reservations.values():
            if (record.reservation_id not in scenery
                    and not isinstance(self.proc.lifetime(service.reservation_row(record), self._live(record.owner)), gate.EndedStep)):
                return True
        if any(self._live(waiting.request.owner) for waiting in self.waiters.values()):
            return True
        return any(gate.between_steps(slot).reservation not in scenery
                   and gate.slot_in_force(slot, self.clock.now())
                   and self._run_alive(gate.between_steps(slot).run)
                   for slot in self.slots.values())

    @contextmanager
    def silent_replies(self) -> Generator[None]:
        with mock.patch.object(self, "_send", return_value=None):
            yield

    @property
    def pending_replies(self) -> dict[str, list[wire.Reply]]:
        return self._pending_replies

    def send_wait(self, connection: service.Connection, reply: wire.Wait) -> None:
        self._send(connection, reply)

    @contextmanager
    def observe_waiter_ordering(self) -> Generator[mock.MagicMock]:
        with mock.patch.object(self, "_ordered_waiters", wraps=self._ordered_waiters) as ordered:
            yield ordered

    @contextmanager
    def observe_wait_initial_states(self) -> Generator[list[wire.Wait | service.NoWaitReply]]:
        before_delivery: list[wire.Wait | service.NoWaitReply] = []
        deliver = self._deliver

        def observe(waiting: service.WaitingAdmission, reply: wire.Reply) -> None:
            before_delivery.append(waiting.last_reply)
            deliver(waiting, reply)

        with mock.patch.object(self, "_deliver", side_effect=observe):
            yield before_delivery


class TestProcesses:
    """Real pidfds with private resident-memory files."""
    def __init__(self, path: Path, *, private: bool = False, private_child_starts: bool = False) -> None:
        self.path: Path = path
        self.private: bool = private
        path.mkdir(parents=True, exist_ok=True)
        self.private_child_starts: bool = private_child_starts
        self.children: dict[int, subprocess.Popen[bytes]] = {}
        self.starts: dict[int, str] = {}
        self.fixture_owners: dict[int, str] = {}

    def spawn(self, used: int = GIB) -> wire.Owner:
        child = subprocess.Popen(["sleep", "300"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.children[child.pid] = child
        start = str(child.pid) if self.private or self.private_child_starts else records.process_start_time(child.pid)
        if start is None:
            raise RuntimeError("child has no process start time")
        self.starts[child.pid] = start
        self.register(wire.Owner(child.pid, start), used)
        return wire.Owner(child.pid, start)

    def register(self, owner: wire.Owner, used: int = 0) -> None:
        """Supply private memory for an owner that a caller process created."""
        self.starts[owner.pid] = owner.start_time
        if not (self.path / str(owner.pid) / "stat").exists():
            write_process(self.path, owner.pid, used, start=owner.start_time)

    def processes(self) -> dict[int, gate.ProcessIdentity]:
        return gate.process_table(self.path)

    def owner_start(self, pid: int) -> service.LiveOwnerIdentity | service.OwnerProcessGone:
        if self.private:
            start = self.starts.get(pid)
        elif self.private_child_starts and (child := self.children.get(pid)) is not None:
            start = self.starts[pid] if child.poll() is None else None
        else:
            start = self.fixture_owners[pid] if pid in self.fixture_owners else records.process_start_time(pid)
        return service.OwnerProcessGone() if start is None else service.LiveOwnerIdentity(start)

    def owner_process(self, pid: int) -> service.OwnerProcessReading:
        if self.private_child_starts and pid in self.children:
            if isinstance(self.owner_start(pid), service.OwnerProcessGone):
                return service.OwnerProcessGone()
            return service.linux_owner_process(pid, self.path)
        return service.linux_owner_process(pid, self.path if self.private else Path("/proc"))

    def pidfd(self, pid: int) -> int:
        return os.pidfd_open(os.getpid() if pid in self.fixture_owners else pid)

    def lifetime(self, row: records.Reservation, owner_live: bool) -> gate.StepLifetime:
        return gate.reservation_lifetime(row, owner_live)

    def kill(self, owner: wire.Owner) -> None:
        child = self.children[owner.pid]
        child.kill()
        _ = child.wait(timeout=TEST_HANG_GUARD_SECS)
        if self.private:
            del self.starts[owner.pid]
            (self.path / str(owner.pid) / "stat").unlink()

    def close(self) -> None:
        for child in self.children.values():
            if child.poll() is None:
                child.kill()
            _ = child.wait(timeout=TEST_HANG_GUARD_SECS)


class PrivateReadings:
    """Count each real gate reader, against only the fixture's fake files."""
    def __init__(self, root: Path) -> None:
        self.root: Path = root
        self.host_path: Path = root / "meminfo"
        self.pressure_path: Path = root / "pressure"
        self.counts: Counter[str] = Counter()

    def host(self) -> records.HostMemory | records.ReadingUnavailable:
        self.counts["host"] += 1
        try:
            return gate.read_meminfo(self.host_path)
        except Exception as error:
            return records.ReadingUnavailable(str(error))

    def pressure(self, host: records.HostMemory, policy: records.AdmissionPolicy) -> records.Pressure:
        self.counts["pressure"] += 1
        return gate.read_pressure(host, policy=policy, pressure_path=self.pressure_path)

    def build_space(self, floor: int) -> records.NoBuildSpaceHold:
        self.counts[f"build_space:{floor}"] += 1
        return records.NoBuildSpaceHold()

    def compilers(self) -> list[records.StepMemory]:
        self.counts["compilers"] += 1
        return gate.sccache_memory()

    def reservation(self, path: Path, row: records.Reservation, now: datetime,
                    processes: dict[int, gate.ProcessIdentity], proc: Path,
                    policy: records.AdmissionPolicy) -> records.StepMemory:
        self.counts[f"reservation:{row['pid']}"] += 1
        return gate.reservation_memory(path, row, now, processes, proc, policy)


class SocketPeer:
    """A protocol connection pumped by the same thread as the epoll server."""
    def __init__(self, fixture: AdmissionFixture, request: wire.Request | str) -> None:
        self.fixture: AdmissionFixture = fixture
        self.socket: socket.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.settimeout(3)
        self.socket.connect(str(fixture.socket_path))
        self.socket.sendall((request if isinstance(request, str) else wire.encode_request(request)).encode())
        self.socket.setblocking(False)
        self.buffer: bytes = b""

    def replies(self) -> list[wire.Reply]:
        for _ in range(4):
            self.fixture.server.run_once(0)
        deadline = time.monotonic() + 3
        while select.select([self.socket], [], [], 0)[0]:
            if time.monotonic() >= deadline:
                raise AssertionError("the private socket did not finish sending within 3 seconds")
            chunk = self.socket.recv(65536)
            if not chunk:
                break
            self.buffer += chunk
        lines = self.buffer.split(b"\n")
        self.buffer = lines.pop()
        return [wire.parse_reply(line) for line in lines]

    def close(self) -> None:
        self.socket.close()


class RefillMark(threading.local):
    clear_pending: bool = False


class FixedSystemReader:
    """Publish private evidence without an operating-system reader."""
    def __init__(self, latest: service.SystemEvidence) -> None:
        self.latest: service.SystemEvidence = latest
        self.plans: list[service.SystemReadingPlan] = []
        self.requests: int = 0

    def update(self, plan: service.SystemReadingPlan) -> None:
        self.plans.append(plan)

    def request_read(self) -> None:
        self.requests += 1

    def raise_failure(self) -> None:
        pass

    def close(self) -> None:
        pass


class GaplessRefill:
    """A patch.dict exit calls clear() and then update(); the clear waits for that update, so no reader sees an empty environment."""
    def __init__(self, environ: MutableMapping[str, str]) -> None:
        self.environ: MutableMapping[str, str] = environ
        self.mark: RefillMark = RefillMark()

    def clear(self) -> None:
        """The clear waits for the next update() from this thread, so a direct os.environ.clear() keeps the environment while a fixture is open."""
        self.mark.clear_pending = True

    def update(self, values: Mapping[str, str] | Iterable[tuple[str, str]] = (), /, **keywords: str) -> None:
        cleared, self.mark.clear_pending = self.mark.clear_pending, False
        target = dict(values, **keywords)
        for key, value in target.items():
            self.environ[key] = value
        if cleared:
            for key in [key for key in self.environ if key not in target]:
                # Another thread can remove the same key first.
                with suppress(KeyError):
                    del self.environ[key]


class LoopAccess:
    """Hold the private loop between its turns. Each entry is a loop_turn, so a sleeping loop wakes at once."""
    def __init__(self, turn: Callable[[], AbstractContextManager[None]]) -> None:
        self.turn: Callable[[], AbstractContextManager[None]] = turn
        self.held: threading.local = threading.local()

    def __enter__(self) -> None:
        turns = cast(list[AbstractContextManager[None]], self.held.__dict__.setdefault("turns", []))
        turn = self.turn()
        turn.__enter__()
        turns.append(turn)

    def __exit__(self, *_details: object) -> None:
        _ = cast(list[AbstractContextManager[None]], self.held.turns).pop().__exit__(None, None, None)


# A test that runs the sender process with its own command patches this back over the fixture's stand-in.
real_run_admission_sender = admission_alerts.run_admission_sender


def refuse_real_sender(command: list[str], *, message: str, timeout: float) -> subprocess.CompletedProcess[str]:
    """Stand in for the alert sender process: a fixture never starts the real scripts/message/send.py."""
    del message, timeout
    return subprocess.CompletedProcess(command, 1, "", "the admission test fixture starts no real sender")


BUILD_QUEUE_HOLDER = duty_holder_fixture(staff.Duty.BUILD_QUEUE_ALERTS, "fixture-build-queue")
BUILD_QUEUE_ADDRESS = f"staff:{BUILD_QUEUE_HOLDER.id}"
_resolve_alert_duty = duty_alert.recipient


def _fixture_alert_recipient(duty: staff.Duty, record: staff.StaffSnapshot | None = None) -> duty_alert.Recipient:
    if record is None and duty is staff.Duty.BUILD_QUEUE_ALERTS:
        record = staff.StaffSnapshot((BUILD_QUEUE_HOLDER,))
    return _resolve_alert_duty(duty, record)


def fixture_candidates(request: wire.PlacementRequest, pin: str) -> tuple[placement.PlacementCandidate, ...] | str:
    """The test's own candidates; a pin to a machine outside them reads the configuration, as the queue does (L2602 part a).

    No caller names a machine, so a step that a producer pinned to hana-gpu sends no pinned hana-gpu candidate.
    A routed Hana step sends its routed hana-gpu reading (List 132), so a pin to a pinned-only machine reads the configuration.
    """
    from scripts.build_targets import target_config

    candidates = request.constraints.candidates
    if not pin or (any(candidate.destination.target == pin for candidate in candidates)
                   and pin not in target_config.pinned_target_names(target_config.read_registry())):
        return candidates
    return service._configured_candidates(request, pin)  # pyright: ignore[reportPrivateUsage]


class AdmissionFixture(ExitStack):
    """Every server test uses this temporary state, socket, clock and owner set."""
    def __init__(self, *, root: Path | None = None, log_dir: Path | None = None,
                 state_dir: Path | None = None, skip_idle_spacing: bool = False, private: bool = False,
                 private_child_starts: bool = False) -> None:
        super().__init__()
        if not hasattr(os, "pidfd_open") or not Path("/sys/fs/cgroup/cgroup.controllers").exists():
            raise unittest.SkipTest("admission service needs Linux pidfd and cgroup v2")
        self.root: Path = root if root is not None else Path(self.enter_context(tempfile.TemporaryDirectory()))
        try:
            self.enter_context(mock.patch.dict(os.environ, gate_isolation_environment(self.root)))
            # The fixture state is temporary, so a sync to disk only costs time; a test that checks a sync patches over it.
            _ = self.enter_context(fsync_skipped())
            _ = self.enter_context(mock.patch.object(duty_alert, "recipient", side_effect=_fixture_alert_recipient))
            # The server sends alerts from a background thread, so an alert can come after a test's own sender
            # patch ends. This patch lasts until the server closes; a test that checks an alert patches over it.
            _ = self.enter_context(mock.patch.object(admission_alerts, "run_admission_sender", side_effect=refuse_real_sender))
            # The reading alert goes to the duty holder; the fixture reads no live staff record.
            _ = self.enter_context(mock.patch.object(service, "reading_alert_recipient", return_value=READING_ALERT_HOLDER))
            self.temporary: Path = self.root / "tmp"
            self.temporary.mkdir(parents=True, exist_ok=True)
            logs = log_dir if log_dir is not None else self.root / "log"
            self.state_dir: Path = state_dir if state_dir is not None else logs / "admission"
            self.state_dir.mkdir(parents=True, exist_ok=True)
            self.scenery_reservations: set[str] = set()
            self.skip_idle_spacing: bool = skip_idle_spacing
            self.clock: FakeClock = FakeClock()
            self.fault: Faults = Faults()
            self.proc: TestProcesses = TestProcesses(self.root / "proc", private=private,
                                                    private_child_starts=private_child_starts)
            _ = self.callback(self.proc.close)
            pressure = self.root / "pressure"
            if not pressure.exists():
                write_pressure_reading(pressure)
            memory = ({"BUILDLOG_MEMINFO": str(self.root / "meminfo"),
                       "BUILDLOG_MEMORY_PRESSURE": str(self.root / "pressure")}
                      if (self.root / "meminfo").exists() else fake_memory_readings(
                          self.root, available_kib=60 * GIB // 1024, total_kib=60 * GIB // 1024))
            environment = {**memory,
                "BUILD_TARGETS_STATE_DIR": str(self.root / "target-state"),
                "GATE_STATE_DIR": str(self.root / "gate-state"),
                "BUILDLOG_BUILDS_CGROUP": str(self.root / "builds.slice"),
                "BUILDLOG_LIVE_MEMORY_TRIPWIRE": str(self.root / "live-memory-reads.jsonl"),
                "LINT_CONFIG_READER": str(Path(__file__).resolve().parents[1] / "lint/lint_config.sh"),
                "BUILDLOG_DIR": str(logs),
                "FOR_YOU_ACTIONS_DIR": str(self.root / "actions"),
                "BUILDLOG_PROC": str(self.proc.path),
                "BUILDLOG_RUN": "",
                "NOTIFY_SOCKET": "", "LISTEN_FDS": "",
                "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions"), "USER_ZONE": "UTC",
                "HOME": str(self.root), "TMPDIR": str(self.temporary),
                **interpreter_cache_environment(self.root / "cache")}
            refill = GaplessRefill(os.environ)
            _ = self.enter_context(mock.patch.object(os.environ, "clear", refill.clear))
            _ = self.enter_context(mock.patch.object(os.environ, "update", refill.update))
            self.enter_context(mock.patch.dict(os.environ, environment))
            _ = os.environ.pop("BUILD_TARGETS_STATE_DIR", None)
            (self.root / ".local/state").mkdir(parents=True, exist_ok=True)
            # Use private settings for socket allocation. AF_UNIX limits the path length.
            self.socket_dir: Path = Path(self.enter_context(shared_socket_directory()))
            self.socket_path: Path = self.socket_dir / "admission.sock"
            os.environ["ADMISSION_SOCKET"] = str(self.socket_path)
            if not (self.root / "build_admission.conf").exists():
                write_memory_config(self.root / "build_admission.conf")
            self.readings: PrivateReadings = PrivateReadings(self.root)
            self.turn_gate: threading.Lock = threading.Lock()
            # The loop holds loop_lock while it waits for events. A test thread takes it only through
            # loop_turn or loop_access, which wake the loop first.
            self.loop_lock: threading.RLock = threading.RLock()
            self.loop_access: LoopAccess = LoopAccess(self.loop_turn)
            self.serving_active: threading.Event = threading.Event()
            self.loop_permission: threading.local = threading.local()
            # The job start of each CI front pid; a fixture never reads a real runner process.
            self.job_starts: dict[int, records.CiJobStart] = {}
            # The test process has no Claude session chain; a test that checks List 845 sets its own role.
            self.caller_role: Callable[[int], named_machines.CallerRole] = (
                lambda pid: named_machines.ProducerCaller("fixture producer"))
            # The test reads no live staff record; a test of a machine permission sets its own rows (List 2602).
            self.member_row: Callable[[str], staff.StaffRow | None] = lambda reference: None
            # The test reads no producer map; a test of a machine ask sets its own producer (List 2760).
            self.member_producer: Callable[[str], staff.StaffRow | None] = lambda member_id: None
            # The queue builds candidates and gate targets from its configuration (List 2760). A fixture keeps the
            # test's own candidates and targets; a test of the queue's reading sets the real function.
            self.step_candidates: service.StepCandidates = fixture_candidates
            self.gate_request: service.GateRequestMaker = lambda request: request
            self.server: ObservedAdmissionServer = self.new_server()
        except BaseException:
            self.close()
            raise
        _ = self.callback(lambda: self.server.close())

    def new_server(self, *, start: bool = True) -> ObservedAdmissionServer:
        server = ObservedAdmissionServer(self.state_dir, self.clock, self.readings, self.proc,
                                         fault=self.fault, socket_path=self.socket_path, check_access=self.require_loop_turn,
                                         before_admission=self.advance_idle_spacing, host_probe=self.read_provider,
                                         job_start_reader=self.read_job_start,
                                         caller_role=lambda pid: self.caller_role(pid),
                                         member_row=lambda reference: self.member_row(reference),
                                         member_producer=lambda member_id: self.member_producer(member_id),
                                         step_candidates=lambda request, pin: self.step_candidates(request, pin),
                                         gate_request=lambda request: self.gate_request(request))
        if start:
            server.start()
        return server

    def read_job_start(self, owner: wire.Owner) -> records.CiJobStart:
        return self.job_starts.get(owner.pid, records.NO_JOB_START)

    def read_provider(self, key: placement.HostEvidenceKey) -> placement.HostEvidence:
        return placement.HostEvidenceUnavailable(key, self.clock.now(), "the fixture has no provider transport")

    def restart(self) -> None:
        self.server.close()
        self.server = self.new_server()

    @contextmanager
    def serving(self) -> Generator[AdmissionFixture]:
        """Run the private loop while a caller uses the socket or starts a child."""
        stopped = threading.Event()
        failures: list[BaseException] = []

        real_monotonic = time.monotonic

        def serve() -> None:
            self.loop_permission.serves_loop = True
            previous = real_monotonic()
            try:
                while not stopped.is_set():
                    with self.loop_turn():
                        current = real_monotonic()
                        self.clock.advance(current - previous)
                        previous = current
                        self.server.run_once(SERVING_POLL_SECONDS)
            except BaseException as error:
                failures.append(error)
                stopped.set()

        worker = threading.Thread(target=serve, name="private-admission-loop")
        self.serving_active.set()
        try:
            cancellation.start_masked_thread(worker)
            yield self
        finally:
            stopped.set()
            try:
                if worker.ident is not None:
                    self.server.wake_loop()
                    worker.join(timeout=TEST_HANG_GUARD_SECS)
                    if worker.is_alive():
                        raise AssertionError(f"the private admission loop did not stop within {TEST_HANG_GUARD_SECS} seconds")
            finally:
                self.serving_active.clear()
            if failures:
                raise failures[0]

    def run_pass(self) -> gate.PassResult:
        """Keep a test pass separate from the private loop's current event."""
        with self.loop_turn():
            result = self.server.run_pass()
            if isinstance(result, gate.UnusableAdmissionConfiguration):
                raise AssertionError(result.reason)
            return result

    def require_loop_turn(self, method: str) -> None:
        if self.serving_active.is_set() and not getattr(self.loop_permission, "depth", 0):
            raise AssertionError(f"{method}: use loop_turn() while the fixture is serving")

    @contextmanager
    def loop_turn(self) -> Generator[None]:
        depth = getattr(self.loop_permission, "depth", 0)
        if depth == 0 and not self.turn_gate.acquire(timeout=TEST_HANG_GUARD_SECS):
            raise AssertionError(f"the private admission loop did not yield within {TEST_HANG_GUARD_SECS} seconds")
        try:
            if depth == 0 and self.serving_active.is_set() and not getattr(self.loop_permission, "serves_loop", False):
                self.server.wake_loop()
            if not self.loop_lock.acquire(timeout=TEST_HANG_GUARD_SECS):
                raise AssertionError(f"the private admission loop did not yield within {TEST_HANG_GUARD_SECS} seconds")
        finally:
            if depth == 0:
                self.turn_gate.release()
        self.loop_permission.depth = depth + 1
        try:
            yield
        finally:
            self.loop_permission.depth -= 1
            self.loop_lock.release()

    def configure(self, **seconds: float) -> None:
        write_memory_config(self.root / "build_admission.conf", **{name: str(value) for name, value in seconds.items()})

    def configure_cloud_lanes(self, maximum: int) -> None:
        _ = write_config_fixture(self.root / "build_targets.conf", f"lanes.claude-aws.claude_commands={maximum}\n")

    def scope_events(self) -> ScopeEvents:
        events = ScopeEvents(self.server.epoll)
        _ = self.enter_context(mock.patch.object(self.server, "epoll", events))
        return events

    def kill_socket_server(self) -> None:
        """Leave the Unix socket inode behind by killing a real server process."""
        self.server.close()
        read_fd, write_fd = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(read_fd)
            try:
                _ = self.new_server()
                _ = os.write(write_fd, b"ready")
                signal.pause()
            finally:
                os._exit(1)
        os.close(write_fd)
        try:
            if not select.select([read_fd], [], [], 3)[0] or os.read(read_fd, 5) != b"ready":
                raise AssertionError("child service did not bind its socket")
        finally:
            os.close(read_fd)
            os.kill(pid, signal.SIGKILL)
            _ = os.waitpid(pid, 0)

    def fixture_owner(self, pid: int, start: str) -> wire.Owner:
        """Keep a caller's private process record alive without using a host PID."""
        owner = wire.Owner(pid, start)
        self.proc.fixture_owners[pid] = start
        self.proc.register(owner)
        return owner

    def run_owner(self) -> wire.RunIdentity:
        """Give a verify run its own process and real pidfd lifetime."""
        owner = self.proc.spawn(used=0)
        return wire.RunIdentity(owner.pid, owner.start_time)

    def end_run(self, run: wire.RunIdentity) -> None:
        """Deliver the run's real exit event while its child steps remain alive."""
        self.end_owner(wire.Owner(run.pid, run.start_time))

    def end_owner(self, owner: wire.Owner) -> None:
        """End a real fixture process and deliver its exit event."""
        self.proc.kill(owner)
        self.server.run_once(0)

    def finish_step(self, request: wire.AdmitRequest, *, end_owner: bool = False) -> wire.Admitted:
        """Admit and release a step without retaining its memory charge."""
        self.allow_next_start()
        with self.loop_turn():
            granted = only_admitted(self.server.handle_request(request))
            self.release(granted)
        if end_owner:
            self.end_owner(request.owner)
        return granted

    def queue_pids(self) -> list[int]:
        """Read the queue order through the public view request."""
        with self.loop_turn():
            reply, = self.server.handle_request(wire.ViewRequest())
        assert isinstance(reply, wire.ViewReply)
        return [row["pid"] for _, row in reply.reading.ordered]

    def end_fixture_owner(self, pid: int) -> None:
        with self.loop_turn():
            del self.proc.fixture_owners[pid]
            events = ScopeEvents(self.server.epoll)
            events.events = [(descriptor, select.EPOLLIN)
                for descriptor, watch in self.server.watchers.items()
                if isinstance(watch, service.OwnerWatch) and watch.owner.pid == pid]
            with mock.patch.object(self.server, "epoll", events):
                self.server.run_once(0)

    def build_history_generation(self) -> records.BuildHistoryGeneration:
        with self.loop_turn():
            reply, = self.server.handle_request(wire.BuildHistoryRequest())
        assert isinstance(reply, wire.BuildHistoryReply)
        return records.BuildHistoryGeneration(reply.generation)

    def request(self, *, need: int = 8 * GIB, owner: wire.Owner | None = None,
                episode: str = "", since: float | None = None, age: float = 0,
                width: records.TestWidth = DEFAULT_WIDTH,
                call: records.Call = DEFAULT_CALL, step: str = "nextest",
                run: wire.RunIdentity | wire.NoRun = wire.NO_RUN) -> wire.AdmitRequest:
        from scripts.build_queue.admission_client import LOADED_ADMISSION_CODE_VERSION

        owner = owner or self.proc.spawn()
        generation: records.BuildHistoryGeneration | records.NoBuildHistoryGeneration = records.NoBuildHistoryGeneration()
        if step == "build":
            generation = self.build_history_generation()
        profile = records.StepProfile("fixture", step, "tree", records.ExpectedPeak(need, "measured", 5),
            estimated_at=self.clock.now() - age, build_history_generation=generation)
        return wire.AdmitRequest(episode or f"episode-{owner.pid}", owner, ("cargo", step),
            str(self.root), self.clock.now() if since is None else since, "",
            wire.Identity(f"session-{owner.pid}", "fixture", step, str(self.root)), call, width,
            profile, False, run=run, code_version=LOADED_ADMISSION_CODE_VERSION)

    def launch(self, *, need: int = 8 * GIB, since: float | None = None) -> wire.LaunchRequest:
        request = self.request(need=need, since=since)
        return wire.LaunchRequest(request.episode, request.owner, request.since,
                                  request.identity, request.profile, code_version=request.code_version)

    def service_request(self, *, runner: str = "runner-a", job: str = "compile",
                        owner: wire.Owner | None = None) -> wire.ServiceEstimateRequest:
        """Request a service estimate without a client profile or history read."""
        from scripts.build_queue.admission_client import LOADED_ADMISSION_CODE_VERSION

        owner = owner or self.proc.spawn()
        sidecar = self.root / f"runner-{owner.pid}.cgroup"
        _ = sidecar.write_text("")
        return wire.ServiceEstimateRequest(f"uid:{os.getuid()}:ci-{owner.pid}", owner,
            ("cargo", "build"), str(self.root), self.clock.now(), str(sidecar),
            records.RepositoryIdentity("fixture-repository", "fixture"), str(self.root), runner, job,
            code_version=LOADED_ADMISSION_CODE_VERSION)

    def account_owner(self, uid: int) -> wire.Owner:
        """Supply an account identity through the private process status reader."""
        owner = self.proc.spawn()
        status = self.proc.path / str(owner.pid) / "status"
        _ = status.write_text(status.read_text() + f"Uid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
        return owner

    @contextmanager
    def peer_account(self, uid: int) -> Generator[None]:
        """Select credentials at the socket boundary without a real runner account."""
        with mock.patch.object(service, "peer_uid", return_value=uid):
            yield

    def connect(self, request: wire.Request | str) -> SocketPeer:
        peer = SocketPeer(self, request)
        _ = self.callback(peer.close)
        return peer

    def completed_queue_change(self, request: wire.Request) -> list[wire.Reply]:
        """Run the private loop until this change replies through its socket."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.connect(str(self.socket_path))
            peer.sendall(wire.encode_request(request).encode())
            with self.loop_turn():
                while not select.select([peer], [], [], 0)[0]:
                    self.server.run_once(float("inf"))
            with peer.makefile("rb") as stream:
                return [wire.parse_reply(stream.readline())]

    def approve_move(self, pid: int, *, words: str = "nate: move it first", actor: str = "user",
                     agent: str = "", approval: approved_moves.WordsApproval | approved_moves.GrantApproval
                     = WORDS_APPROVAL, unit: str = "", to_place: int = 1) -> approved_moves.MoveProgress:
        """Record an approved move of the waiting run of this pid, then run one pass (List 408)."""
        with self.loop_turn():
            key = next(waiting.row.get("move_id", "") for waiting in self.server.waiters.values()
                       if waiting.row["pid"] == pid)
            approved_moves.save_action(self.state_dir, approved_moves.PersonAction(
                f"move-{pid}-{uuid.uuid4().hex[:8]}", approved_moves.MoveRun(key, 0, approval, to_place),
                unit, actor, agent, self.clock.now(), words))
            _ = self.run_pass()
            return self.server.moves

    def occupy_host(self) -> wire.Admitted:
        """Keep one measured run active without another memory keep-aside.

        The scenery run gets room to start, then the test's own memory reading returns (List 2671).
        """
        meminfo = self.readings.host_path
        saved = meminfo.read_text() if meminfo.exists() else None
        if saved is not None:
            _ = meminfo.write_text(re.sub(r"^MemAvailable:.*$", "MemAvailable: " + str(60 * GIB // 1024) + " kB",
                                          saved, flags=re.MULTILINE))
        with self.loop_turn():
            request = self.request(need=GIB, run=self.run_owner())
            request = replace(request, sidecar=str(self.scope(request.owner)))
            try:
                grant = only_admitted(self.server.handle_request(request))
            finally:
                if saved is not None:
                    _ = meminfo.write_text(saved)
            self.scenery_reservations.add(grant.reservation)
            self.allow_next_start()
            return grant

    def caller_reservations(self) -> dict[str, admission_state.ReservationRecord]:
        """Return caller reservations without the occupied-host scenery."""
        with self.loop_turn():
            return {episode: record for episode, record in self.server.reservations.items()
                    if record.reservation_id not in self.scenery_reservations}

    def callers_released(self) -> bool:
        """Check that every caller released its wait and reservation."""
        with self.loop_turn():
            return not self.server.waiters and not self.caller_reservations()

    def hold_starts(self, *, unreadable: bool = False) -> None:
        """Hold new starts without creating a running reservation."""
        path = self.readings.pressure_path
        if unreadable:
            path.unlink()
        else:
            write_pressure_reading(path, full_avg10=99)

    def release(self, grant: wire.Admitted) -> None:
        """Release one grant through the private service loop."""
        with self.loop_turn():
            replies = self.server.handle_request(wire.ReleaseRequest(
                f"release-{grant.reservation}", grant.reservation, 0))
        if replies != [wire.Ok()]:
            raise AssertionError(replies)

    def allow_next_start(self) -> None:
        """Move the fake clock to the next permitted new start."""
        with self.loop_turn():
            spacing = self.server.spacing
            if isinstance(spacing, records.NextStartAt) and spacing.at > self.clock.now():
                self.clock.advance(spacing.at - self.clock.now())

    def advance_idle_spacing(self) -> None:
        """Skip the delay between starts without changing the clock when no caller remains live."""
        if self.skip_idle_spacing and not self.server.caller_live(self.scenery_reservations):
            self.server.spacing = records.ReadyToStart()

    def free(self, available: int) -> None:
        _ = fake_memory_readings(self.root, available_kib=available // 1024,
                                 total_kib=60 * GIB // 1024)

    def compiler(self, used: int) -> None:
        path = self.root / "builds.slice/sccache.service/memory.stat"
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(f"anon {used}\nshmem 0\ninactive_file 0\n")
        _ = (path.parent / "memory.current").write_text(str(used))

    def history(self) -> list[dict[str, object]]:
        from scripts.build_queue import step_estimator

        path = self.state_dir / "anon_peaks.jsonl"
        return list(step_estimator.anonymous_history_rows(path))


    def state_text(self) -> str:
        return (self.state_dir / "state.json").read_text()

    def transient_scope(self) -> tuple[wire.Owner, Path, Callable[[], None]]:
        """A real kernfs scope event, with all memory readings still supplied privately."""
        unit = f"admission-fixture-{uuid.uuid4().hex}.scope"
        probe = subprocess.run(["systemctl", "--user", "show-environment"],
            capture_output=True, timeout=3, check=False)
        if probe.returncode:
            raise unittest.SkipTest("real transient scope needs a user systemd manager")
        child: subprocess.Popen[bytes] = subprocess.Popen([
            "systemd-run", "--user", "--scope", "--quiet", "--collect", "--expand-environment=no", f"--unit={unit}",
            "sh", "-c", "echo $$; sleep 300 & wait"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        def stop() -> None:
            _ = subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True,
                               timeout=3, check=False)
            if child.poll() is None:
                child.kill()
            _ = child.wait(timeout=3)
            if child.stdout is not None:
                child.stdout.close()
        _ = self.callback(stop)
        assert child.stdout is not None
        if not select.select([child.stdout], [], [], 3)[0]:
            raise unittest.SkipTest("user systemd cannot start a transient scope")
        line = cast(bytes, child.stdout.readline()).strip()
        if not line.isdigit():
            raise unittest.SkipTest("user systemd refused the transient scope")
        pid = int(line)
        start = records.process_start_time(pid)
        if start is None:
            raise RuntimeError("scope shell exited before the test")
        query = subprocess.run(["systemctl", "--user", "show", "--property=ControlGroup", "--value", unit],
                               capture_output=True, text=True, timeout=3, check=True)
        directory = Path("/sys/fs/cgroup") / query.stdout.strip().lstrip("/")
        self.proc.starts[pid] = start
        write_process(self.proc.path, pid, GIB)
        return wire.Owner(pid, start), directory, stop

    def scope(self, owner: wire.Owner, *, folder: str = "", members: tuple[int, ...] | None = None,
              current: int = GIB, anonymous: int = GIB, swap: int = 0) -> Path:
        directory = self.root / (folder or f"scope-{owner.pid}")
        write_scope(directory, members=(owner.pid,) if members is None else members,
                    current=current, anonymous=anonymous, swap=swap)
        sidecar = self.root / f"sample-{owner.pid}.cgroup"
        _ = sidecar.write_text(str(directory))
        return sidecar

    def scoped_peak(self, admitted: wire.Admitted, peak: int = 8 * GIB) -> None:
        # The finalizer records only sampled scoped steps; give it the same evidence as a sampler.
        _ = Path(admitted.max_path).write_text(str(peak))


def only_admitted(replies: list[wire.Reply]) -> wire.Admitted:
    admissions = [reply for reply in replies if isinstance(reply, wire.Admitted)]
    if len(admissions) != 1:
        raise AssertionError(f"expected one admission, got {replies!r}")
    return admissions[0]


class TimedChunk:
    def __init__(self, seconds: float, data: bytes) -> None:
        self.seconds: float = seconds
        self.data: bytes = data


class Exchange:
    """One peer connection's sends, silence, closure or connect failure."""
    def __init__(self, *events: bytes | TimedChunk | Exception,
                 connect_error: OSError | None = None,
                 answer: Callable[[wire.Request], wire.Reply] | None = None,
                 after_send: dict[int, tuple[bytes | TimedChunk | Exception, ...]] | None = None) -> None:
        self.events: list[bytes | TimedChunk | Exception] = list(events)
        self.connect_error: OSError | None = connect_error
        self.answer: Callable[[wire.Request], wire.Reply] | None = answer
        self.after_send: dict[int, tuple[bytes | TimedChunk | Exception, ...]] = after_send or {}
        self.writable: bool = True


class ScriptSocket:
    def __init__(self, transport: ScriptedTransport, exchange: Exchange) -> None:
        self.transport: ScriptedTransport = transport
        self.exchange: Exchange = exchange
        self.timeout: float = 0
        self.closed: bool = False
        self.ready_fd: int | None = None
        self.nonblocking: bool = False
        self.sent: bool = False
        self.send_count: int = 0
        self.timed_event: TimedChunk | None = None
        self.ready_at: float = math.inf

    def __enter__(self) -> ScriptSocket:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def settimeout(self, timeout: float) -> None:
        self.timeout = timeout
        self.transport.timeouts.append(timeout)

    def setblocking(self, blocking: bool) -> None:
        self.nonblocking = not blocking

    def connect_ex(self, path: str) -> int:
        try:
            self.connect(path)
        except FileNotFoundError:
            return errno.ENOENT
        except ConnectionRefusedError:
            return errno.ECONNREFUSED
        except OSError as error:
            return error.errno or errno.EIO
        return 0

    def getsockopt(self, _level: int, _option: int) -> int:
        return 0

    def send(self, data: bytes) -> int:
        self.sendall(data)
        return len(data)

    def connect(self, path: str) -> None:
        self.transport.paths.append(path)
        if self.exchange.connect_error is not None:
            raise self.exchange.connect_error

    def sendall(self, data: bytes) -> None:
        self.sent = True
        request = wire.parse_request(data)
        self.transport.requests.append(request)
        self.send_count += 1
        self.exchange.events.extend(self.exchange.after_send.get(self.send_count, ()))
        if self.exchange.answer is not None:
            self.exchange.events.append(reply_bytes(self.exchange.answer(request)))
        if self.nonblocking:
            _ = self.next_read()

    def next_read(self) -> float:
        if not self.sent or not self.exchange.events:
            return math.inf
        event = self.exchange.events[0]
        if isinstance(event, TimeoutError):
            return math.inf
        now = self.transport.clock.monotonic()
        if not isinstance(event, TimedChunk):
            return now
        if event is not self.timed_event:
            self.timed_event = event
            self.ready_at = now + event.seconds
        return self.ready_at

    def recv(self, size: int) -> bytes:
        if not self.exchange.events:
            raise BlockingIOError(errno.EWOULDBLOCK, "no input ready")
        now = self.transport.clock.monotonic()
        ready_at = self.next_read()
        if self.nonblocking and ready_at > now:
            raise BlockingIOError(errno.EWOULDBLOCK, "no input ready")
        event = self.exchange.events.pop(0)
        self.timed_event = None
        if isinstance(event, TimedChunk):
            if not self.nonblocking:
                self.transport.clock.advance(max(0, ready_at - now))
            event = event.data
        if isinstance(event, TimeoutError):
            self.transport.clock.advance(self.timeout)
        if isinstance(event, Exception):
            raise event
        if len(event) > size:
            self.exchange.events.insert(0, event[size:])
        if self.nonblocking:
            _ = self.next_read()
        return event[:size]

    def close(self) -> None:
        if self.ready_fd is not None:
            os.close(self.ready_fd)
            self.ready_fd = None
        self.closed = True

    def fileno(self) -> int:
        if self.ready_fd is None:
            self.ready_fd, write_fd = os.pipe()
            os.close(write_fd)
        return self.ready_fd


class ScriptedSelector:
    def __init__(self, transport: ScriptedTransport) -> None:
        self.transport: ScriptedTransport = transport
        self.readers: dict[ScriptSocket, int] = {}

    def __enter__(self) -> ScriptedSelector:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def close(self) -> None:
        self.readers.clear()

    def register(self, reader: ScriptSocket, events: int) -> None:
        self.readers[reader] = events

    def modify(self, reader: ScriptSocket, events: int) -> None:
        self.readers[reader] = events

    def unregister(self, reader: ScriptSocket) -> None:
        del self.readers[reader]

    def select(self, timeout: float) -> list[tuple[ScriptedSelectorKey, int]]:
        now = self.transport.clock.monotonic()
        ready_at = now + max(0, timeout)
        for reader, events in self.readers.items():
            if events & EVENT_READ:
                ready_at = min(ready_at, reader.next_read())
            if events & EVENT_WRITE and reader.exchange.writable:
                ready_at = now
        self.transport.clock.advance(ready_at - now)
        ready = [
            (ScriptedSelectorKey(reader), mask)
            for reader, events in self.readers.items()
            if (mask := ((events & EVENT_READ if reader.next_read() <= ready_at else 0)
                         | (events & EVENT_WRITE if reader.exchange.writable else 0)))
        ]
        if not ready and timeout > 0:
            for reader in self.readers:
                if reader.exchange.events and isinstance(reader.exchange.events[0], TimeoutError):
                    _ = reader.exchange.events.pop(0)
                    _ = reader.next_read()
            self.transport.selector_timeouts.append(timeout)
            self.transport.on_selector_timeout()
        return ready


@dataclass(frozen=True)
class ScriptedSelectorKey:
    fileobj: ScriptSocket


class ScriptedTransport:
    """The client's real framing and retry loop, with deterministic peer faults."""
    def __init__(self, clock: FakeClock, *exchanges: Exchange) -> None:
        self.clock: FakeClock = clock
        self.exchanges: list[Exchange] = list(exchanges)
        self.requests: list[wire.Request] = []
        self.paths: list[str] = []
        self.timeouts: list[float] = []
        self.selector_timeouts: list[float] = []
        self.on_selector_timeout: Callable[[], None] = lambda: None
        self.attempts: list[float] = []
        self.sockets: list[ScriptSocket] = []

    def socket(self, *_args: object, **_kwargs: object) -> ScriptSocket:
        self.attempts.append(self.clock.monotonic())
        if not self.exchanges:
            raise AssertionError("client made an unexpected extra connection")
        connection = ScriptSocket(self, self.exchanges.pop(0))
        self.sockets.append(connection)
        return connection

    def selector(self) -> ScriptedSelector:
        return ScriptedSelector(self)


def reply_bytes(reply: wire.Reply) -> bytes:
    return wire.encode_reply(reply).encode()


def publish_fixture_view(directory: Path, reading: records.QueueRead, written_at: float,
                         pass_interval: float = 30) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    queue_snapshot.write_view_snapshot(directory, written_at, written_at + pass_interval,
                                       reply_bytes(wire.ViewReply(reading)))


def queue_decision(available: int, total: int | records.UnknownHostTotal, need: int,
                   running: list[records.StepMemory], pressure: records.Pressure = records.NO_PRESSURE_HOLD,
                   *, policy: records.AdmissionPolicy = FIXTURE_POLICY) -> records.AdmissionDecision:
    """Check a queued request while a held slot prevents the alone exception."""
    steps: list[records.RunningStep] = []
    reservations: list[records.Reservation] = []
    for index, memory in enumerate(running, 1):
        promise = (memory.bytes if isinstance(memory, records.PromisedMemory) else
                   memory.promise.bytes if isinstance(memory, records.MeasuredMemory)
                   and not isinstance(memory.promise, records.NoPromise) else 0)
        step = records.RunningStep(str(index), "fixture", "check", "/fixture", promise, memory, pid=index)
        steps.append(step)
        if records.running_has_reservation(step):
            reservations.append(fixture_reservation(index, promise))
    slots = () if reservations else (blocking_slot(NOW),)
    row: records.Waiter = {"pid": 1000, "start_time": "1000", "need": need, "since": NOW}
    inputs = records.QueueInputs([(Path("1000.waiting"), row)], tuple(steps), tuple(reservations),
        records.HostMemory(available, total), pressure, records.ReadyToStart(), NOW, slots=slots)
    return gate.admission_pass(inputs, NOW, policy).rows[0].decision


def wait_reply(reason: records.WaitReason, position: int = 1, head: str = "head",
               text: str = "free memory") -> wire.Wait:
    """Build a held reply with the same decision fields as a real pass."""
    peak = records.ExpectedPeak(8 * GIB, "fallback", 0)
    decision = queue_decision(0, 60 * GIB, peak.bytes, [], policy=admission_policy_fixture())
    snapshot = records.AdmissionWaitSnapshot(decision, peak, (), 0, "repo", "nextest",
                                         admission_policy_fixture(), ())
    return wire.Wait(reason, position, head, text, snapshot)


def snapshot_with_head_cause(snapshot: records.AdmissionWaitSnapshot,
                             cause: records.HeadCause) -> records.AdmissionWaitSnapshot:
    """Supply the cause that a real admission pass captures."""
    status = records.HeadAdmissionStatus(snapshot.decision, snapshot.peak.bytes,
                                      snapshot.available, cause=cause)
    return replace(snapshot, head_reason=status)


def admitted_reply(reservation: str = "stem", need: int = GIB, source: str = "new-source",
                   max_path: str = "stem.max", wave_path: str = "stem.wave") -> wire.Admitted:
    """Supply the grant context used by sampler and client protocol tests."""
    return wire.Admitted(reservation, need, source, max_path, wave_path,
                         {"reservation_id": reservation, "need": need})


_caller_services: dict[str, AdmissionFixture] = {}
PRIVATE_HOST_ALLOWED = placement.AllowedHost()


@dataclass(frozen=True)
class PrivateHostEvidence(placement.FreshHostEvidence):
    """Identify the claim that supplies the holder, including a claim before adoption."""

    holder_claim: placement.ProviderClaimReference | placement.NoProviderClaim = placement.NoProviderClaim()


def _register_real_ancestry(fixture: AdmissionFixture, pid: int) -> None:
    """Copy a real claim holder and its real ancestors below the test process into the private table.

    The service proves a holder descends from its submitting coordinator. A holder
    started through a launcher sits several processes below that coordinator.
    """
    while pid > 1 and pid != os.getpid():
        start = records.process_start_time(pid)
        if start is None:
            return
        fixture.proc.register(wire.Owner(pid, start))
        parent = int(Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[1])
        write_process(fixture.proc.path, pid, parent=parent, start=start)
        pid = parent


def private_provider_evidence(fixture: AdmissionFixture, key: placement.HostEvidenceKey,
                              paths: claim_state.StatePaths,
                              eligibility: placement.HostEligibility = PRIVATE_HOST_ALLOWED) -> PrivateHostEvidence:
    """Read only the fixture's provider records and checked local process identities."""
    from scripts.mac_test import mac_test

    adopted: list[placement.AdoptedProviderClaim] = []
    cleanup: list[placement.RetainedCleanupClaim] = []
    with claim_state.locked(paths.lock):
        claims = claim_state.read_claims(paths)
    holder: placement.ResourceHolder = placement.ResourceHolderUnknown()
    holder_claim: placement.ProviderClaimReference | placement.NoProviderClaim = placement.NoProviderClaim()
    diagnostic: placement.BusyProviderDiagnostic | placement.NoProviderDiagnostic = placement.NO_PROVIDER_DIAGNOSTIC
    scope = None
    if key.destination.provider == "local":
        from scripts.build_hold import build_hold
        from scripts.build_targets import build_targets

        directory = fixture.root / "build-hold"
        owner = key.local_hold_owner
        lineage = (build_targets.read_caller_lineage(fixture.proc.path, owner.pid, owner.start_time)
                   if isinstance(owner, placement.SubmittingOwner) and owner.host == fixture.server.host
                   else build_targets.UnavailableCallerLineage("the local caller identity is unavailable"))
        blocking = build_targets.hold_waited_on(build_hold.home_holds(directory), key.session, directory, lineage)
        if not isinstance(blocking, build_targets.NoBlockingHold):
            eligibility = placement.TemporaryExclusion("blocked")
            try:
                _ = uuid.UUID(blocking.key)
            except ValueError:
                holder = placement.ResourceHolderUnit(blocking.name)
            else:
                holder = placement.ResourceHolderSession(blocking.key)
    else:
        block = mac_test.blocking_claim_block(paths, key.session, fixture.server.owner_lineage(key.local_hold_owner))
        if not isinstance(block, mac_test.NoMacBlock):
            eligibility = placement.TemporaryExclusion("blocked")
        scope = claim_state.target_claim_scope(paths, key.repository) if claims else None
    generation = ""
    controller = paths.directory / "controller.json"
    if controller.exists():
        document = cast(dict[str, object], json.loads(controller.read_text()))
        generation = str(document.get("generation", ""))
    for held in claims:
        record = held.record
        supplies_holder = (scope is not None and isinstance(holder_claim, placement.NoProviderClaim)
                           and mac_test.scopes_overlap(held.scope, scope) and mac_test.run_is_live(record))
        if not supplies_holder and "remote_host" not in record:
            continue
        reference = placement.ProviderClaimReference(key.destination.provider, key.destination.target,
            held.scope, record["claim_id"], record["episode"], record["attempt"])
        if supplies_holder:
            holder_claim = reference
            if isinstance(eligibility, placement.AllowedHost) and not mac_test.run_is_kept(record):
                eligibility = placement.TemporaryExclusion("busy")
            if isinstance(eligibility, placement.TemporaryExclusion) and eligibility.reason == "busy":
                diagnostic = placement.BusyProviderDiagnostic(key.destination.target, record["what"], record["since"])
            if session_id := record.get("holder_session") or record["submitting_session"]:
                holder = placement.ResourceHolderSession(session_id)
        if "remote_host" not in record:
            continue
        if record.get("cleanup_pending", False):
            cleanup.append(placement.RetainedCleanupClaim(reference, "private cleanup remains unresolved"))
            continue
        pid = record["pid"]
        start = records.process_start_time(pid)
        if start is not None and start == record["proc_start"]:
            _register_real_ancestry(fixture, pid)
        session_id = record["submitting_session"]
        adopted.append(placement.AdoptedProviderClaim(reference,
            placement.ClaimHolderIdentity(fixture.server.host, pid, record["proc_start"]),
            OwningSession(session_id) if session_id else NoOwningSession(),
            record["remote_host"], record.get("instance_generation", "")))
    return PrivateHostEvidence(key, fixture.clock.now(), generation, eligibility, tuple(adopted), tuple(cleanup),
        holder=holder, provider_diagnostic=diagnostic, holder_claim=holder_claim)


class CallerProviderControls:
    """Control private provider evidence without choosing a placement."""

    def __init__(self, fixture: AdmissionFixture) -> None:
        self.fixture: AdmissionFixture = fixture
        self.reader: Callable[[placement.HostEvidenceKey], placement.HostEvidence] = fixture.server.host_probe
        self.hosts: dict[str, placement.HostEligibility] = {}
        self.starting: dict[str, Path] = {}
        self.observations: list[placement.HostEvidenceKey] = []

    def read(self, key: placement.HostEvidenceKey) -> placement.HostEvidence:
        self.observations.append(key)
        evidence = self.reader(key)
        supplied = isinstance(evidence, placement.FreshHostEvidence)
        if not isinstance(evidence, placement.FreshHostEvidence):
            if key.destination.target not in self.hosts:
                return evidence
            evidence = private_provider_evidence(self.fixture, key, self.claim_paths(key.destination.target),
                                                self.hosts[key.destination.target])
        elif key.destination.provider == "local":
            evidence = private_provider_evidence(self.fixture, key, claim_state.StatePaths(self.fixture.root / "local-provider"),
                                                evidence.eligibility)
        eligibility = self.hosts.get(key.destination.target, evidence.eligibility) if supplied else evidence.eligibility
        marker = self.starting.get(key.destination.target)
        if marker is not None and marker.exists():
            eligibility = placement.TemporaryExclusion("starting")
        return replace(evidence, eligibility=eligibility)

    def set_host(self, target: str, eligibility: placement.HostEligibility) -> None:
        with self.fixture.loop_turn():
            self.hosts[target] = eligibility
            for reader in self.fixture.server.host_readers.values():
                if reader.key.destination.target == target and isinstance(reader.latest, placement.FreshHostEvidence):
                    self.fixture.server.publish_host_evidence(replace(reader.latest, eligibility=eligibility))

    def advance(self, seconds: float) -> None:
        with self.fixture.loop_turn():
            self.fixture.clock.advance(seconds)
            self.fixture.server.next_pass = self.fixture.clock.monotonic()

    def claim_paths(self, target: str) -> claim_state.StatePaths:
        directory = (self.fixture.root / "mac-state" if target == "mac" else
                     self.fixture.root / "home/.local/state/build-targets" / target)
        return claim_state.StatePaths(directory, target, platform="macos" if target == "mac" else "linux")

    def claims(self, target: str) -> tuple[claim_state.HeldClaim, ...]:
        paths = self.claim_paths(target)
        with claim_state.locked(paths.lock):
            return tuple(claim_state.read_claims(paths))

    def memory_waits(self) -> tuple[wire.Wait, ...]:
        with self.fixture.loop_turn():
            return tuple(waiting.last_reply for waiting in self.fixture.server.waiters.values()
                         if isinstance(waiting.last_reply, wire.Wait))


_caller_controls: dict[str, CallerProviderControls] = {}


def private_caller_provider(fixture: AdmissionFixture, environment: dict[str, str],
                            key: placement.HostEvidenceKey) -> placement.HostEvidence:
    """Read provider controls from private caller files."""
    eligibility: placement.HostEligibility = placement.AllowedHost()
    if key.destination.provider != "local":
        busy = environment.get("TEST_RUNNER_BUSY_UNTIL", "")
        state = Path(environment.get("TEST_RUNNER_STATE", str(fixture.root / "runner-state")))
        available = state / "available-gib"
        attempts = state / "runner-events.jsonl"
        allow_refusal = environment.get("TEST_PROVIDER_ALLOW_RUNNER_REFUSALS") == "1"
        if environment.get("TEST_FREE_NOW_ONCE"):
            allow_refusal = not attempts.exists() or len(attempts.read_text().splitlines()) < 2
        if available.exists() and float(available.read_text()) == 0:
            eligibility = placement.TemporaryExclusion("disk")
        elif busy and not Path(busy).exists() and not allow_refusal:
            eligibility = placement.TemporaryExclusion(environment.get("TEST_RUNNER_BUSY_REASON", "busy"))
        elif environment.get("TEST_RUNNER_MAC") == "declined" and not allow_refusal:
            eligibility = placement.TemporaryExclusion(environment.get("TEST_RUNNER_REASON") or "busy")
    directory = (fixture.root / "local-provider" if key.destination.provider == "local" else
                 Path(environment["MAC_TEST_STATE_DIR"]) if key.destination.provider == "mac" else
                 Path(environment["HOME"]) / ".local/state/build-targets" / key.destination.target)
    paths = claim_state.StatePaths(directory, key.destination.target,
        platform="macos" if key.destination.provider == "mac" else "linux")
    return private_provider_evidence(fixture, key, paths, eligibility)


def caller_provider_controls(test: unittest.TestCase, fixture: AdmissionFixture) -> CallerProviderControls:
    """Share provider controls across the caller fixture and its observers."""
    key = str(fixture.socket_path)
    controls = _caller_controls.get(key)
    if controls is None:
        controls = CallerProviderControls(fixture)
        _caller_controls[key] = controls
        test.addCleanup(_caller_controls.pop, key)
        fixture.server.host_probe = controls.read
    return controls


def caller_admission(test: unittest.TestCase, root: Path, environment: dict[str, str],
                     *, skip_idle_spacing: bool = True) -> AdmissionFixture:
    """Use the one server for existing caller fixtures and their child processes."""
    existing = _caller_services.get(environment.get("ADMISSION_SOCKET", ""))
    if existing is not None and existing.root == root and not existing.server.closed:
        if not skip_idle_spacing:
            existing.skip_idle_spacing = False
        return existing
    _ = test.enterContext(LauncherHangGuard(test.id()).protect())
    fixture = test.enterContext(AdmissionFixture(root=root, log_dir=Path(environment["BUILDLOG_DIR"]),
                                               skip_idle_spacing=skip_idle_spacing))
    _caller_services[str(fixture.socket_path)] = fixture
    test.addCleanup(_caller_services.pop, str(fixture.socket_path))
    fixture.clock.epoch = time.time()
    def provider(key: placement.HostEvidenceKey) -> placement.HostEvidence:
        if key.destination.provider == "local":
            return placement.FreshHostEvidence(key, fixture.clock.now(), "", placement.AllowedHost())
        return placement.HostEvidenceUnavailable(
            key, fixture.clock.now(), "the caller fixture has no provider transport")

    fixture.server.host_probe = provider
    _ = environment.setdefault("LINT_CONFIG_READER", os.environ["LINT_CONFIG_READER"])
    if not records.owner_given(environment):
        # A child process with no owner says the fixture started it, so the queue never refuses it.
        environment["CLAUDE_SESSION_NAME"] = FIXTURE_OWNER
    for key in ("XDG_CACHE_HOME", "USER_ZONE", "ADMISSION_SOCKET", "BUILDLOG_PROC", "BUILDLOG_MEMINFO",
                "BUILDLOG_MEMORY_PRESSURE", "BUILDLOG_BUILDS_CGROUP", "BUILDLOG_CI_CGROUP", "BUILDLOG_LIVE_MEMORY_TRIPWIRE"):
        environment[key] = os.environ[key]
    _ = fixture.enter_context(fixture.serving())
    return fixture
