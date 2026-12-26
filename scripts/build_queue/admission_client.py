"""Admission socket client, with bounded queries and replay-safe acquisitions."""
from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Generator, Iterable, Sequence
from contextlib import AbstractContextManager, contextmanager, redirect_stderr, redirect_stdout
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from enum import Enum, auto
from importlib import import_module
import errno
import json
import math
import os
from pathlib import Path
from runpy import run_path
from selectors import DefaultSelector, EVENT_READ, EVENT_WRITE, SelectorKey
import socket
import shlex
import subprocess
import sys
import time
from types import TracebackType
from typing import TYPE_CHECKING, Callable, IO, Protocol, TextIO, cast
import uuid


def _placement_startup_lock() -> int | None:
    """Restart the place-step CLI with its read lock held."""
    if __name__ != "__main__" or sys.argv[1:2] != ["place-step"]:
        return None
    marker = "DEVTOOLS_PLACEMENT_MOVE_LOCK_FD"
    inherited = os.environ.pop(marker, "")
    if inherited:
        fd = int(inherited)
        os.set_inheritable(fd, False)
        return fd
    root = Path(__file__).resolve().parents[2]
    lock_file = root / "scripts/lib/checkout_move_lock.py"
    shared = cast(Callable[[], AbstractContextManager[int]], run_path(str(lock_file))["shared"])
    with shared() as fd:
        os.set_inheritable(fd, True)
        environment = {**os.environ, marker: str(fd)}
        if __spec__ is not None:
            inherited_path = environment.get("PYTHONPATH", "")
            startup = str(root / "scripts/lib/python_startup")
            environment["PYTHONPATH"] = os.pathsep.join(filter(None, (startup, inherited_path)))
        os.execve(sys.executable, sys.orig_argv, environment)


_startup_move_lock = _placement_startup_lock()

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from scripts.build_queue import execution_identity
from scripts.build_queue import admission_code, pending_replacement, placement, snapshot_codec
from scripts.build_queue.machine_pin_client import NoAnswer, machine_pin as machine_pin
from scripts.build_queue import admission_wire as status_wire
from scripts.build_queue.admission_wire import NAMED_MACHINES_RULE, REPLACED_REASON, WITHDRAWN_REASON
from scripts.build_queue.admission_wire import assignment_what
from scripts.build_queue.admission_wire import parse_run_identity as parse_run_identity
from scripts.build_queue.admission_wire import read_assignment as read_assignment
from scripts.build_queue.admission_wire import write_assignment as write_assignment
from scripts.build_hold import owning_session
from scripts.build_hold.shared_state_defaults import DEFAULT_ADMISSION_SOCKET
from scripts.build_targets import target_config
from scripts.direct import step_selection
if TYPE_CHECKING:
    from scripts.build_queue import admission_protocol as wire, admission_records as records
else:
    from scripts.build_queue import admission_wire as wire
from scripts.build_queue.system_clock import SystemClock

from scripts.lib import conf, process_stat
from scripts.lib.atomic_file import atomic_sample, write_text_atomic
from scripts.lib.run_number import RunNumber, process_run_number, typed_run_number

ITEM_ENV = "BUILDLOG_ITEM"
ITEM_SOURCE_ENV = "BUILDLOG_ITEM_SOURCE"
LAUNCH_WAIT_LIMIT_REASON = "launch wait limit reached without admission"
LOADED_ADMISSION_CODE_VERSION = admission_code.caller_code_version()

class ClientClock(Protocol):
    def now(self) -> float: ...
    def monotonic(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...


class PlacementConstraintBuilder(Protocol):
    """Read fixed caller policy without importing the provider command cycle."""

    def __call__(self, repo_root: Path, package: str,
                 kind: placement.CommandKind,
                 command: tuple[str, ...], session: placement.SubmittingSession,
                 source_key: execution_identity.SourceIdentity, routing: target_config.Routing,
                 selection: step_selection.TargetSelection, *, writes_tree: bool,
                 gpu_test_targets: tuple[str, ...] = ()) -> placement.PlacementConstraints: ...


def placement_constraint_builder() -> PlacementConstraintBuilder:
    """Load the fixed placement policy when a caller needs it."""
    return cast(PlacementConstraintBuilder, getattr(
        import_module("scripts.build_targets.build_targets"), "fixed_placement_constraints"))


CLOCK: ClientClock = SystemClock()


class TransportUnavailable(ConnectionError):
    pass


class CheckerFailure(ValueError):
    pass


class _QueueUnreachable(Exception):
    pass


class PlacementStatusUnreachable(wire.AdmissionUnavailable):
    """The service gave no answer about a placement. A refusal or an unusable answer is not this error."""


# place-step --no-retry exits with this status in an outage; the caller's shell waits and calls again.
PLACEMENT_OUTAGE_STATUS = 69


class OutageHandOff(Exception):
    """The service is unreachable and the caller's shell waits out the outage, so no Python process stays open in it."""

    def __init__(self, since: float, reconnect_seconds: float, noticed: float) -> None:
        super().__init__(since, reconnect_seconds, noticed)
        self.since: float = since
        self.reconnect_seconds: float = reconnect_seconds
        self.noticed: float = noticed


@dataclass
class _NoRetry:
    """The wall times of the outage start and of its last outage line; None when this call is the first."""
    since: float | None
    noticed: float | None = None


_no_retry: _NoRetry | None = None


def _continues_outage() -> bool:
    return _no_retry is not None and _no_retry.since is not None


def _outage_last_line() -> float | None:
    """The wall time of the last outage line when this call continues an outage; None otherwise."""
    if _no_retry is None or _no_retry.since is None:
        return None
    return _no_retry.noticed if _no_retry.noticed is not None else _no_retry.since


@contextmanager
def outage_hand_off(since: float | None, noticed: float | None) -> Generator[None]:
    """A placement, build history or token report call in this scope raises OutageHandOff in an outage.

    So no Python process waits out the outage (List 2710).

    since and noticed continue an outage that an earlier call handed off; None starts a new one.
    """
    global _no_retry
    previous = _no_retry
    _no_retry = _NoRetry(since, noticed)
    try:
        yield
    finally:
        _no_retry = previous


def _end_outage() -> None:
    """A reply ends the outage, so later calls of this process print no second reconnect line."""
    global _no_retry
    if _continues_outage():
        _no_retry = _NoRetry(None)


def _whole_seconds(key: str, fallback: int) -> int:
    raw = os.environ.get(key, str(fallback))
    return int(raw) if raw.isdecimal() else fallback


def _connect(timeout: float) -> socket.socket:
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        connection.settimeout(timeout)
        connection.connect(str(wire.admission_socket_path()))
    except BaseException:
        connection.close()
        raise
    return connection


def _remaining_seconds(deadline: float) -> float:
    left = deadline - CLOCK.monotonic()
    if left <= 0:
        raise TimeoutError("no answer")
    return left


def _line(connection: socket.socket, pending: bytearray, deadline: float) -> bytes:
    while b"\n" not in pending:
        connection.settimeout(_remaining_seconds(deadline))
        chunk = connection.recv(65536)
        if not chunk:
            raise TransportUnavailable("closed connection")
        pending.extend(chunk)
    return _take_line(pending)


def _take_line(pending: bytearray) -> bytes:
    end = pending.index(b"\n")
    line = bytes(pending[:end])
    del pending[:end + 1]
    return line


def _parse_acquisition_reply(line: bytes, request: wire.Request) -> wire.Reply:
    try:
        with snapshot_codec.snapshot_read_policy(snapshot_codec.SnapshotReadPolicy.ACQUISITION_FIELDS):
            return wire.parse_reply(line, request)
    except ValueError as error:
        raise CheckerFailure(str(error)) from error


class AcquisitionDeadline(Enum):
    LAUNCH = auto()
    UNREACHABLE = auto()


type DeadlineStop = AcquisitionDeadline | CheckerFailure
type CheckDeadline = Callable[[], DeadlineStop | None]
type AdmissionRequest = wire.AdmitRequest | wire.LaunchRequest | wire.ServiceEstimateRequest
type AdmissionReply = wire.Admitted | wire.LaunchAdmitted | wire.Refused
type CallReply = AdmissionReply | wire.Ok | wire.MachinePermissionGranted | wire.BuildHistoryReply | LeftQueue | wire.Assignment | wire.LocalPlacementGranted | wire.PlacementWait | wire.DispatchStatus | wire.FirstAuthorization | status_wire.PlacementStatusReply


@dataclass
class AdmissionStream:
    pending: bytearray = field(default_factory=bytearray)
    replies: deque[wire.Reply | CheckerFailure] = field(default_factory=deque)
    connecting: bool = False
    received_wait: bool = False
    history_lookup: int | None = None
    outgoing: bytes = b""
    error: OSError | None = None


def _acquisition_socket() -> socket.socket:
    return socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)


class AcquisitionSockets:
    def __init__(self, selector: DefaultSelector, reservations: dict[str, wire.Admitted],
                 record_failure: Callable[[BaseException, str], None]) -> None:
        self.selector: DefaultSelector = selector
        self.record_failure: Callable[[BaseException, str], None] = record_failure
        self.streams: dict[socket.socket, AdmissionStream] = {}
        self.owner: socket.socket | None = None
        self.reservations: dict[str, wire.Admitted] = reservations

    def open(self, request: AdmissionRequest, deadline: CheckDeadline) -> DeadlineStop | None:
        # A failed replacement cannot restore the old socket's deadline authority.
        self.owner = None
        if (expired := deadline()) is not None:
            return expired
        connection: socket.socket | None = None
        failure: BaseException | None = None
        try:
            connection = _acquisition_socket()
            connection.setblocking(False)
            path = str(wire.admission_socket_path())
            if (expired := deadline()) is not None:
                return expired
            result = connection.connect_ex(path)
            if result not in (0, errno.EISCONN, errno.EINPROGRESS, errno.EALREADY, errno.EINTR):
                raise OSError(result, os.strerror(result))
            outgoing = wire.encode_request(request).encode()
            if (expired := deadline()) is not None:
                return expired
            stream = AdmissionStream(connecting=result not in (0, errno.EISCONN), outgoing=outgoing)
            _ = self.selector.register(connection, EVENT_READ | EVENT_WRITE)
            self.streams[connection] = stream
            self.owner = connection
        except BaseException as error:
            failure = error
            raise
        finally:
            if connection is not None and connection not in self.streams:
                try:
                    connection.close()
                except BaseException as error:
                    if isinstance(failure, KeyboardInterrupt) and isinstance(error, KeyboardInterrupt):
                        self.record_failure(failure, "socket setup")
                    if failure is None or isinstance(error, KeyboardInterrupt):
                        raise
                    failure.add_note(f"socket close failed: {error}")
        return None

    def fail(self, connection: socket.socket, stream: AdmissionStream, error: OSError) -> None:
        _ = self.selector.unregister(connection)
        stream.error = error

    def prune(self) -> list[tuple[socket.socket, OSError]]:
        failed: list[tuple[socket.socket, OSError]] = []
        for connection, stream in tuple(self.streams.items()):
            if stream.error is not None and not stream.replies:
                failed.append((connection, stream.error))
                connection.close()
                del self.streams[connection]
        return failed

    def close(self, cleanup: AdmissionResources) -> None:
        for connection, stream in self.streams.items():
            if stream.error is None:
                cleanup.run(lambda: self.selector.unregister(connection))
            cleanup.run(connection.close)
        self.streams.clear()
        cleanup.run(self.selector.close)

    def send(self, connection: socket.socket, request: wire.Request,
             deadline: CheckDeadline) -> DeadlineStop | None:
        stream = self.streams[connection]
        assert not stream.outgoing
        outgoing = wire.encode_request(request).encode()
        if (expired := deadline()) is not None:
            return expired
        if isinstance(request, (wire.AdmitRequest, wire.LaunchRequest, wire.ServiceEstimateRequest)):
            stream.received_wait = False
        stream.outgoing = outgoing
        _ = self.selector.modify(connection, EVENT_READ | EVENT_WRITE)
        return None

    def terminal(self) -> AdmissionReply | None:
        refusal: wire.Refused | None = None
        for stream in reversed(self.streams.values()):
            for reply in stream.replies:
                if isinstance(reply, (wire.Admitted, wire.LaunchAdmitted)):
                    return reply
                if refusal is None and isinstance(reply, wire.Refused):
                    refusal = reply
        return refusal

    def next_reply(self) -> tuple[socket.socket, wire.Reply | CheckerFailure] | None:
        for connection, stream in reversed(self.streams.items()):
            if stream.replies:
                return connection, stream.replies[0]
        return None

    def read_ready(self, ready: list[tuple[SelectorKey, int]], request: AdmissionRequest) -> bool:
        received = False
        for key, mask in ready:
            connection = cast(socket.socket, key.fileobj)
            stream = self.streams[connection]
            if mask & EVENT_READ and not stream.connecting and self.receive(connection, stream, request):
                received = True
        return received

    def drain(self, request: AdmissionRequest) -> None:
        while self.read_ready(self.selector.select(0), request):
            pass

    def poll(self, request: AdmissionRequest, timeout: float, deadline: CheckDeadline) -> None:
        ready = self.selector.select(timeout)
        _ = self.read_ready(ready, request)
        if self.terminal() is not None or deadline() is not None:
            return
        for key, mask in ready:
            connection = cast(socket.socket, key.fileobj)
            stream = self.streams[connection]
            if mask & EVENT_WRITE and stream.error is None:
                if self.write(connection, stream, request, deadline) is not None:
                    return

    def write(self, connection: socket.socket, stream: AdmissionStream, request: AdmissionRequest,
              deadline: CheckDeadline) -> DeadlineStop | None:
        try:
            if stream.connecting:
                error = connection.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if error:
                    raise OSError(error, os.strerror(error))
                stream.connecting = False
            if (expired := deadline()) is not None:
                return expired
            stream.outgoing = stream.outgoing[connection.send(stream.outgoing):]
            if not stream.outgoing:
                _ = self.selector.modify(connection, EVENT_READ)
        except BlockingIOError:
            pass
        except OSError as error:
            if not stream.connecting:
                self.drain(request)
            if stream.error is None:
                self.fail(connection, stream, error)
        return None

    def receive(self, connection: socket.socket, stream: AdmissionStream, request: AdmissionRequest) -> bool:
        try:
            chunk = connection.recv(65536)
            if not chunk:
                raise TransportUnavailable("closed connection")
        except (BlockingIOError, TimeoutError):
            return False
        except OSError as error:
            self.fail(connection, stream, error)
            return False
        stream.pending.extend(chunk)
        while b"\n" in stream.pending:
            try:
                reply = _parse_acquisition_reply(_take_line(stream.pending), request)
                if isinstance(reply, wire.Admitted):
                    _ = self.reservations.setdefault(reply.reservation, reply)
                if isinstance(reply, wire.Wait):
                    stream.received_wait = True
                stream.replies.append(reply)
            except CheckerFailure as error:
                stream.replies.append(error)
        return True


class AdmissionResources:
    def __init__(self, selector: DefaultSelector) -> None:
        self.reservations: dict[str, wire.Admitted] = {}
        self.sockets: AcquisitionSockets = AcquisitionSockets(selector, self.reservations, self.failed)
        self.keep: wire.Admitted | wire.LaunchAdmitted | None = None
        self.abort: BaseException | None = None
        self.interrupted: bool = False
        self.refusal: wire.Refused | None = None

    def __enter__(self) -> AdmissionResources:
        return self

    def failed(self, error: BaseException, operation: str) -> None:
        if isinstance(error, KeyboardInterrupt):
            if self.interrupted:
                raise error
            self.interrupted = True
        if self.abort is None:
            self.abort = error
        else:
            self.abort.add_note(f"{operation} failed: {error}")

    def run(self, operation: Callable[[], object]) -> None:
        try:
            _ = operation()
        except BaseException as error:
            self.failed(error, "socket cleanup")

    def release(self, grant: wire.Admitted) -> None:
        try:
            reply = release(grant.reservation, 1, grant.cleanup_timing)
        except BaseException as error:
            self.failed(error, f"release of {grant.reservation}")
        else:
            if isinstance(reply, wire.Refused):
                if self.abort is not None:
                    self.abort.add_note(f"release of {grant.reservation} refused: {reply.reason}")
                if self.refusal is None:
                    self.refusal = reply

    def __exit__(self, _kind: type[BaseException] | None, error: BaseException | None,
                 _traceback: TracebackType | None) -> None:
        if error is not None:
            self.failed(error, "admission completion")
        self.sockets.close(self)
        keep = self.keep if isinstance(self.keep, wire.Admitted) else None
        for grant in self.reservations.values():
            if keep is None or grant.reservation != keep.reservation:
                self.release(grant)
        if keep is not None and (self.abort is not None or self.refusal is not None):
            self.release(keep)
        if self.abort is not None:
            raise self.abort


def _is_placement_control(request: wire.Request) -> bool:
    return isinstance(request, (wire.ClaimFailure, wire.ConsumePermission, wire.ExecutionReport,
                                wire.CancelPlacement, wire.SettlementRequest))


def _waits_for_live_service(request: wire.Request) -> bool:
    """A placement call waits while a live service is slow, and fails at once when it is down."""
    return _is_placement_control(request) or (
        isinstance(request, status_wire.PlacementStatusRequest) and not request.include_permission)


def _query(request: wire.ViewRequest | wire.ExplainRequest | wire.MineRequest | wire.MachinePinRequest | wire.PlacementRequest
           | wire.ClaimFailure | wire.ConsumePermission | wire.ExecutionReport | wire.PrerequisiteReport
           | wire.CancelPlacement | wire.SettlementRequest | wire.EndStepPlanRequest
           | status_wire.PlacementStatusRequest, *, wait_for_service: bool = True) -> wire.Reply:
    if wait_for_service and _waits_for_live_service(request):
        reply = _call(request, lambda _wait: None, report_refusal=False)
        if isinstance(reply, LeftQueue):
            raise _QueueLeft()
        if isinstance(reply, wire.Refused):
            raise wire.AdmissionUnavailable(reply.reason)
        return reply
    from scripts.build_queue import admission_protocol as protocol, admission_records as records
    assert isinstance(request, protocol.CallerCode)
    request = replace(request, code_version=LOADED_ADMISSION_CODE_VERSION)
    timeout = records.read_memory_config().query_timeout_seconds
    deadline = CLOCK.monotonic() + timeout
    try:
        with _connect(_remaining_seconds(deadline)) as connection:
            outgoing = protocol.encode_request(request).encode()
            connection.settimeout(_remaining_seconds(deadline))
            connection.sendall(outgoing)
            line = _line(connection, bytearray(), deadline)
            reply = protocol.parse_reply(line, request)
            if isinstance(reply, protocol.Refused):
                raise protocol.AdmissionUnavailable(reply.reason)
            return reply
    except FileNotFoundError as error:
        raise protocol.AdmissionUnavailable("no socket") from error
    except ConnectionRefusedError as error:
        raise protocol.AdmissionUnavailable("connect refused") from error
    except TimeoutError as error:
        raise protocol.AdmissionUnavailable(f"no answer in {timeout:g} s") from error
    except (OSError, ValueError) as error:
        raise protocol.AdmissionUnavailable(str(error) or "invalid answer") from error


def placement_status(episode: str, attempt: str) -> status_wire.PlacementStatusReply:
    """Read a saved attempt without requesting authorization."""
    reply = _query(status_wire.PlacementStatusRequest(episode, attempt))
    if isinstance(reply, status_wire.PlacementStatusReply):
        return reply
    raise wire.AdmissionUnavailable("invalid placement status answer")


def _print_placement_permission(episode: str, attempt: str) -> int:
    """Read launch permission once within the query time limit.

    The service accepts a settled refusal after consumption only with proof that nothing of the step runs,
    so `not_started` needs no confirmed Mac cleanup. An earlier command can have ended with success.
    The claim watcher releases a kept claim. After `unreachable`, the next step for the Mac can also take it over.
    """
    reply = _query(status_wire.PlacementStatusRequest(episode, attempt, include_permission=True))
    if isinstance(reply, status_wire.PlacementStatusReply) and isinstance(reply.status, status_wire.KnownPlacementStatus):
        permission, report = reply.status.permission, reply.status.report
        if isinstance(permission, placement.PermissionAvailable):
            print("available")
            return 0
        if (isinstance(permission, placement.PermissionConsumed)
                and isinstance(report, placement.TerminalAttemptReport)
                and isinstance(report.outcome, (placement.PrelaunchRefused, execution_identity.HanaCommandAdmissionRefused))
                and isinstance(report.path, placement.DispatchPathSettled)):
            print("not_started")
            return 0
        if isinstance(permission, placement.PermissionConsumed):
            print("consumed")
            return 0
    print("unknown")
    return 1


def _print_placement_status(episode: str, attempt: str) -> int:
    try:
        status = placement_status(episode, attempt).status
    except PlacementStatusUnreachable:
        # The Mac cargo gate reads this record as a lost link. A refusal prints no record.
        print("unreachable\t-\t-\t-\t-\t-")
        raise
    if isinstance(status, status_wire.UnknownPlacementStatus):
        print("unknown\t-\t-\t-\t-\t-")
        return 1
    from scripts.build_hold.owning_session import OwningSession

    assignment = status.assignment
    current = isinstance(status.state, placement.CurrentAssignment)
    owner = assignment.owner
    fields = ("current" if current else "closed", assignment.destination.target,
        f"{owner.host}:{owner.pid}:{owner.start_time}",
        assignment.session.session_id if isinstance(assignment.session, OwningSession) else "-",
        status.claim.claim_id if isinstance(status.claim, placement.ProviderClaimReference) else "-",
        status.state.reason if isinstance(status.state, placement.ClosedAssignment) else "-")
    print("\t".join(value.replace("\t", " ").replace("\n", " ").replace("\r", " ") for value in fields))
    return 0 if current else 1


def request_placement(request: wire.PlacementRequest, *, report_refusal: bool = True
                      ) -> wire.Assignment | wire.LocalPlacementGranted | wire.PlacementWait | wire.DispatchStatus:
    """Request a durable destination without selecting a fallback in the caller."""
    from scripts.build_queue.admission_records import NoStepPlan

    if (isinstance(request.plan, NoStepPlan) and isinstance(request.run, wire.RunIdentity)
            and isinstance(request.purpose, placement.NormalStep)):
        request = replace(request, plan=caller_step_plan())
    reply = _call(request, lambda _wait: None, report_refusal=report_refusal)
    if isinstance(reply, LeftQueue):
        raise _QueueLeft()
    if isinstance(reply, wire.Refused):
        if (line := replaced_line(reply.reason, request.identity.unit)) is not None:
            raise RunReplaced(line)
        if reply.reason.startswith(NAMED_MACHINES_RULE):
            raise NamedMachinesRefused(reply.reason)
        if replacement_refused(reply.reason):
            raise ReplacementRefused(reply.reason)
        raise wire.AdmissionUnavailable(reply.reason)
    if isinstance(reply, (wire.Assignment, wire.LocalPlacementGranted, wire.PlacementWait, wire.DispatchStatus)):
        return reply
    raise wire.AdmissionUnavailable("invalid placement answer")


def acquire_placement(request: wire.PlacementRequest
                      ) -> wire.Assignment | wire.LocalPlacementGranted | wire.PlacementWait | wire.DispatchStatus | LeftQueue:
    return or_left_queue(lambda: request_placement(request))


def or_left_queue[Answer](ask: Callable[[], Answer]) -> Answer | LeftQueue:
    """Return cancellation as an outcome for callers outside the command parser."""
    try:
        return ask()
    except _QueueLeft:
        return LeftQueue()


def report_prerequisite(request: wire.PrerequisiteReport, *, unit: str = "", report_refusal: bool = True) -> wire.Ok:
    reply = _call(request, lambda _wait: None, report_refusal=report_refusal)
    if isinstance(reply, LeftQueue):
        raise _QueueLeft()
    if isinstance(reply, wire.Ok):
        return reply
    if isinstance(reply, wire.Refused):
        if (line := replaced_line(reply.reason, unit)) is not None:
            raise RunReplaced(line)
        if replacement_refused(reply.reason):
            raise ReplacementRefused(reply.reason)
        if not report_refusal:
            raise wire.AdmissionUnavailable(reply.reason)
    raise wire.AdmissionUnavailable("invalid prerequisite answer")


def cancel_placement(request: wire.CancelPlacement, *, unit: str = "") -> wire.Ok | wire.DispatchStatus:
    """Cancel a placement. A DispatchStatus answer keeps an AWS claim current until its provider settles."""
    try:
        reply = _query(request)
    except wire.AdmissionUnavailable as error:
        if (line := replaced_line(error.reason, unit)) is not None:
            raise RunReplaced(line) from error
        raise
    if isinstance(reply, (wire.Ok, wire.DispatchStatus)):
        return reply
    raise wire.AdmissionUnavailable("invalid cancellation answer")


@dataclass(frozen=True)
class KeepPlacementPrerequisite:
    pass


KEEP_PLACEMENT_PREREQUISITE = KeepPlacementPrerequisite()
# "after-grant" is the caller that takes its cargo token after a local grant, so the service
# needs no token before that grant. "required" is the older caller that holds the token
# before its grant; the service gives it no local grant until it reports the token held.
# Both forms use the existing wire values, so any running service reads them.
TOKEN_REQUIRED_CHOICES = ("after-grant", "required")


def token_prerequisite(choice: str) -> placement.TokenRequired | placement.TokenNotRequired:
    return placement.TokenNotRequired() if choice == "after-grant" else placement.TokenRequired()


def finish_step(path: Path, status: int, reason: str = "", *,
                prerequisite: placement.LocalExecutionPrerequisite | KeepPlacementPrerequisite = KEEP_PLACEMENT_PREREQUISITE,
                ending: wire.ReleaseEnding = "result") -> wire.DispatchStatus:
    reply = read_assignment(path)
    if not isinstance(reply, wire.LocalPlacementGranted):
        raise wire.AdmissionUnavailable("finish-step requires a local grant")
    return finish_local(reply, status, reason, prerequisite=prerequisite, ending=ending)


def finish_local(reply: wire.LocalPlacementGranted, status: int, reason: str = "", *,
                 prerequisite: placement.LocalExecutionPrerequisite | KeepPlacementPrerequisite = KEEP_PLACEMENT_PREREQUISITE,
                 ending: wire.ReleaseEnding = "result") -> wire.DispatchStatus:
    """Release a local grant with its status, and close its attempt; a reason closes it as refused before launch."""
    from scripts.build_queue import placement

    if not isinstance(prerequisite, KeepPlacementPrerequisite):
        _ = report_prerequisite(wire.PrerequisiteReport(uuid.uuid4().hex,
            reply.assignment.episode, reply.assignment.owner, prerequisite))
    if not reason:
        _ = release(reply.grant.reservation, status, reply.grant.cleanup_timing, ending)
    result = report_execution(wire.ExecutionReport(uuid.uuid4().hex, reply.assignment, placement.NoProviderClaim(),
        execution_identity.ExecutionNotStarted() if reason else execution_identity.ExecutionEvidenceUnavailable("the local command has ended", CLOCK.now()),
        placement.PrelaunchRefused(reason) if reason else placement.AttemptCompleted(status),
        placement.DispatchPathSettled()))
    if result.assignment != reply.assignment or result.state != placement.ClosedAssignment(reason or "completed"):
        raise wire.AdmissionUnavailable("the service did not confirm the end of the local attempt")
    if reason:
        # An older service can close the attempt without releasing its grant.
        _ = release(reply.grant.reservation, status, reply.grant.cleanup_timing)
    return result


def claim_failure(request: wire.ClaimFailure) -> wire.DispatchStatus:
    reply = _query(request)
    if isinstance(reply, wire.DispatchStatus):
        return reply
    raise wire.AdmissionUnavailable("invalid claim failure answer")


def consume_permission(request: wire.ConsumePermission) -> wire.FirstAuthorization | wire.DispatchStatus:
    """A repeated call can return status but cannot restore a lost authorization."""
    reply = _query(request)
    if isinstance(reply, (wire.FirstAuthorization, wire.DispatchStatus)):
        return reply
    raise wire.AdmissionUnavailable("invalid permission answer")


def report_execution(request: wire.ExecutionReport, *, wait_for_service: bool = True) -> wire.DispatchStatus:
    reply = _query(request, wait_for_service=wait_for_service)
    if isinstance(reply, wire.DispatchStatus):
        return reply
    raise wire.AdmissionUnavailable("invalid execution report answer")


def request_settlement(request: wire.SettlementRequest) -> None:
    if not isinstance(_query(request), wire.Ok):
        raise wire.AdmissionUnavailable("invalid settlement answer")


class _HistoryNeeded(BaseException):
    pass


@dataclass(frozen=True)
class HistoryPending:
    lookup_id: int
    connection: socket.socket
    deadline: float


@dataclass(frozen=True)
class HistoryDone:
    generation: records.BuildHistoryGeneration


@dataclass
class EstimateRefresh:
    estimated_at: float
    history: HistoryPending | HistoryDone | None = None


_ESTIMATE_REFRESH: ContextVar[EstimateRefresh | None] = ContextVar("estimate_refresh", default=None)


@dataclass(frozen=True)
class ReadConfigurationAtUse:
    """Read local admission configuration when a request needs it."""


READ_CONFIGURATION_AT_USE = ReadConfigurationAtUse()


def build_history_generation(configuration: records.MemoryConfig | ReadConfigurationAtUse = READ_CONFIGURATION_AT_USE) -> records.BuildHistoryGeneration:
    """Read the generation before reading build history."""
    from scripts.build_queue import admission_records as records
    refreshing = _ESTIMATE_REFRESH.get()
    if refreshing is not None:
        if not isinstance(refreshing.history, HistoryDone):
            raise _HistoryNeeded()
        return refreshing.history.generation
    reply = _call(wire.BuildHistoryRequest(), lambda _wait: None, configuration=configuration)
    if isinstance(reply, LeftQueue):
        raise _QueueLeft()
    if isinstance(reply, wire.Refused):
        raise CheckerFailure(reply.reason)
    if not isinstance(reply, wire.BuildHistoryReply) or reply.generation < 0:
        raise CheckerFailure("invalid build history generation answer")
    return records.BuildHistoryGeneration(reply.generation)


def view() -> records.QueueRead | wire.CloudQueueRead:
    from scripts.build_queue import admission_protocol as wire, admission_records as records
    reply = _query(wire.ViewRequest())
    if not isinstance(reply, wire.ViewReply):
        raise wire.AdmissionUnavailable("invalid view answer")
    records.warn_configuration_diagnostics(reply.reading.diagnostics)
    return reply.reading


def explain() -> records.QueueExplanation:
    from scripts.build_queue import admission_protocol as wire, admission_records as records
    reply = _query(wire.ExplainRequest())
    if not isinstance(reply, wire.ExplainReply):
        raise wire.AdmissionUnavailable("invalid explanation answer")
    records.warn_configuration_diagnostics(reply.diagnostics)
    return reply.explanation


def mine(session_id: str) -> records.QueueRead | wire.CloudQueueRead:
    from scripts.build_queue import admission_protocol as wire, admission_records as records
    reply = _query(wire.MineRequest(session_id))
    if not isinstance(reply, wire.MineReply):
        raise wire.AdmissionUnavailable("invalid step answer")
    records.warn_configuration_diagnostics(reply.reading.diagnostics)
    return reply.reading


def _refreshed(first: wire.AdmitRequest | wire.LaunchRequest,
               refresh: Callable[[], wire.AdmitRequest | wire.LaunchRequest], *,
               refreshing: EstimateRefresh | None = None
               ) -> wire.AdmitRequest | wire.LaunchRequest:
    token = _ESTIMATE_REFRESH.set(refreshing)
    try:
        updated = refresh()
    finally:
        _ESTIMATE_REFRESH.reset(token)
    # A refresh changes estimates only, never the step's identity or place.
    if isinstance(first, wire.AdmitRequest) and isinstance(updated, wire.AdmitRequest):
        if isinstance(first.place, wire.CloudPlace):
            return first
        return replace(first, profile=updated.profile, fresh_test=updated.fresh_test)
    if isinstance(first, wire.LaunchRequest) and isinstance(updated, wire.LaunchRequest):
        return replace(first, profile=updated.profile)
    raise CheckerFailure("refresh changed request kind")


@dataclass(frozen=True)
class LeftQueue:
    pass


class _QueueLeft(Exception):
    pass


@dataclass
class AcquisitionRetry:
    deadline: float
    launch_without_wait: bool = False
    next_leave: float = float("inf")
    last_outage_line: float = float("-inf")
    leave_interval: float = float("inf")
    unreachable_deadline: float = float("inf")

    def start_leave_schedule(self, interval: float) -> None:
        self.leave_interval = interval
        if self.next_leave == float("inf") and (
                os.environ.get("LINT_QUEUE_LEAVE_HOOK") or os.environ.get("BUILDLOG_MAC_IDLE_HOOK")):
            self.next_leave = CLOCK.monotonic() + self.leave_interval

    def left_queue(self) -> bool:
        if CLOCK.monotonic() < self.next_leave:
            return False
        left = _leave_queue()
        self.next_leave = CLOCK.monotonic() + self.leave_interval
        return left

    def expired(self, checker: CheckerRetry | None = None, *,
                checker_due: bool = False) -> DeadlineStop | None:
        now = CLOCK.monotonic()
        if now >= self.deadline:
            return AcquisitionDeadline.LAUNCH
        if now >= self.unreachable_deadline:
            return AcquisitionDeadline.UNREACHABLE
        if checker is not None and (now > checker.deadline or now == checker.deadline and not checker_due):
            return CheckerFailure(checker.reason)
        return None

    def bound(self, seconds: float) -> float:
        return max(0.0, min(seconds, self.deadline - CLOCK.monotonic(),
                            self.next_leave - CLOCK.monotonic(), self.unreachable_deadline - CLOCK.monotonic()))


_ACQUISITION_RETRY: ContextVar[AcquisitionRetry | None] = ContextVar("acquisition_retry", default=None)


def launch_wait_limit_seconds() -> int:
    return _whole_seconds("BUILDLOG_MEM_WAIT_LIMIT_S", 900)


@contextmanager
def placement_acquisition() -> Generator[None]:
    """Preserve one leave schedule across placement replies and estimate requests."""
    token = _ACQUISITION_RETRY.set(AcquisitionRetry(float("inf")))
    try:
        yield
    except _QueueUnreachable as error:
        raise wire.AdmissionUnavailable(str(error)) from error
    finally:
        _ACQUISITION_RETRY.reset(token)


def _no_attempt_hook() -> None:
    pass


@dataclass(frozen=True)
class AdmissionHoldCheck:
    wait_until_free: Callable[[], None]
    admits: Callable[[], bool]

    def __call__(self) -> None:
        self.wait_until_free()


def _leave_queue() -> bool:
    hook = os.environ.get("LINT_QUEUE_LEAVE_HOOK") or os.environ.get("BUILDLOG_MAC_IDLE_HOOK")
    if not hook:
        return False
    retry = _ACQUISITION_RETRY.get()
    deadline = retry.unreachable_deadline if retry is not None else math.inf
    remaining = deadline - CLOCK.monotonic()
    if remaining <= 0:
        return False
    try:
        return subprocess.run(["/bin/sh", "-c", hook], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            timeout=None if remaining == math.inf else remaining).returncode == 0
    except subprocess.TimeoutExpired:
        return False


class RunReplaced(wire.AdmissionUnavailable):
    """A newer run of the unit took the place of this run."""


class PlacementRefused(wire.AdmissionUnavailable):
    """The service refused the request and gave the caller a reason."""


class NamedMachinesRefused(PlacementRefused):
    """The queue refused the named machines of a caller that is not a showrunner (List 845)."""


class ReplacementRefused(PlacementRefused):
    """The service refused the --replace run numbers, so the run never entered the line (List 590)."""


def replaced_line(reason: str, unit: str) -> str | None:
    """Give the line for a refusal that ends a replaced or withdrawn run, or None for another refusal."""
    if reason == WITHDRAWN_REASON:
        return f"Withdrawn: {unit or 'this unit'} removed this waiting run with queue_place.py withdraw."
    if reason == REPLACED_REASON:
        return f"Replaced: a newer run of {unit or 'this unit'} took the place of this run."
    return None


def replacement_refused(reason: str) -> bool:
    """True for the service's refusal of the --replace run numbers."""
    return reason.startswith("--replace ")


def _refused(reason: str, *, checker: bool = False) -> wire.Refused:
    # The client of a replaced or withdrawn run knows its unit, so it shows that line itself.
    if reason not in (REPLACED_REASON, WITHDRAWN_REASON):
        text = f"memory admission check failed ({reason}); step refused" if checker else reason
        print(text, file=sys.stderr)
    return wire.Refused(reason)


RESERVED_STEP_ENV = "BUILDLOG_RESERVED_STEP"


@dataclass(frozen=True)
class OuterReservation:
    reservation: str
    pid: int


@dataclass(frozen=True)
class NoOuterReservation:
    pass


def cpu_pool_path() -> Path:
    return Path(os.environ.get("BUILDLOG_JOBSERVER_FIFO", "/dev/steve"))


def _has_live_ancestor(owner_pid: int, owner_start: str) -> bool:
    from scripts.build_queue import admission_records as records

    pid = os.getppid()
    seen: set[int] = set()
    child_start = math.inf
    while pid > 0 and pid not in seen:
        seen.add(pid)
        try:
            fields = process_stat.process_fields(pid)
            start = fields[19]
            start_tick = int(start)
            if start_tick > child_start or records.process_start_time(pid) != start:
                return False
            if pid == owner_pid:
                return start == owner_start
            pid, child_start = int(fields[1]), start_tick
        except (OSError, ValueError, IndexError):
            return False
    return False


def _outer_row(*, match_cpu_pool: bool) -> tuple[OuterReservation, dict[str, object]] | None:
    """Find the live parent reservation for this queue or the shared CPU pool, with its state row."""
    marker = os.environ.get(RESERVED_STEP_ENV, "")
    if not marker:
        return None
    from scripts.build_queue import admission_records as records
    from scripts.buildlog import store

    try:
        reservation, raw_pid, directory, *resources = marker.split("\t")
        pid = int(raw_pid)
        if not reservation or pid <= 0 or len(resources) > 2:
            return None
        if resources:
            socket_path, *cpu_pool = resources
            parent_socket = Path(socket_path or DEFAULT_ADMISSION_SOCKET)
            same_queue = parent_socket.is_absolute() and parent_socket.resolve() == wire.admission_socket_path().resolve()
            same_cpu_pool = match_cpu_pool and cpu_pool == [str(cpu_pool_path().resolve())]
        else:
            same_queue = Path(directory).resolve() == (store.root() / "admission").resolve()
            same_cpu_pool = False
        if not (same_queue or same_cpu_pool):
            return None
        start = records.process_start_time(pid)
        if start is None or not _has_live_ancestor(pid, start):
            return None
        state = cast(object, json.loads((Path(directory) / "state.json").read_text()))
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict):
        return None
    reservations = cast(dict[str, object], state).get("reservations")
    if not isinstance(reservations, dict):
        return None
    for value in cast(dict[str, object], reservations).values():
        if not isinstance(value, dict):
            continue
        row = cast(dict[str, object], value)
        owner = row.get("owner")
        if (row.get("reservation_id") == reservation and row.get("ending") == {"kind": "NotEnding"}
                and row.get("finalization") == {"kind": "NoFinalizationIntent"}
                and isinstance(owner, dict)
                and cast(dict[str, object], owner).get("pid") == pid
                and cast(dict[str, object], owner).get("start_time") == start):
            return OuterReservation(reservation, pid), row
    return None


def outer_reservation(*, match_cpu_pool: bool = False) -> OuterReservation | NoOuterReservation:
    """Find the live parent reservation for this queue or the shared CPU pool."""
    found = _outer_row(match_cpu_pool=match_cpu_pool)
    return NoOuterReservation() if found is None else found[0]


SELF_CGROUP = Path("/proc/self/cgroup")


def in_reservation(reservation: str) -> bool:
    """This process runs in the scope of reservation, the live outer reservation of this queue.

    The reservation sidecar names the scope. A scope in the detached run slice counts only when
    BUILDLOG_STEP_SCOPE names it.
    """
    found = _outer_row(match_cpu_pool=False)
    if found is None or found[0].reservation != reservation:
        return False
    sidecar = found[1].get("sidecar")
    if not isinstance(sidecar, str) or not sidecar:
        return False
    try:
        scope = Path(sidecar).read_text().strip()
        lines = SELF_CGROUP.read_text().splitlines()
    except OSError:
        return False
    for line in lines:
        if line.startswith("0::") and "/builds.slice/" in line and f"/sys/fs/cgroup{line[3:]}" == scope:
            return ("/builds.slice/builds-detached.slice/" not in line
                    or os.environ.get("BUILDLOG_STEP_SCOPE") == scope)
    return False


def nested_reservation_reason() -> str:
    outer = outer_reservation()
    if isinstance(outer, OuterReservation):
        return (f"verify step cannot run inside reserved step {outer.reservation} (pid {outer.pid}); "
                + "run it outside the outer step")
    return ""


class AdmissionRefusalHandler(Protocol):
    def __call__(self, reason: str, *, checker: bool = False) -> wire.Refused: ...


def _call(request: wire.Request, on_wait: Callable[[wire.Wait], None],
          refresh: Callable[[], wire.AdmitRequest | wire.LaunchRequest] | None = None,
          *, attempt: Callable[[], None] = _no_attempt_hook, report_refusal: bool = True,
          configuration: records.MemoryConfig | wire.AcquisitionTiming | wire.CleanupTiming | ReadConfigurationAtUse = READ_CONFIGURATION_AT_USE
          ) -> CallReply:
    def refuse(reason: str, *, checker: bool = False) -> wire.Refused:
        return _refused(reason, checker=checker) if report_refusal else wire.Refused(reason)

    if isinstance(request, (wire.AdmitRequest, wire.ServiceEstimateRequest, wire.LaunchRequest,
                            wire.PlacementRequest)):
        reason = nested_reservation_reason()
        if reason:
            return refuse(reason)
        try:
            if isinstance(request, wire.ServiceEstimateRequest):
                if request.item is None and (item := _request_item()) is not None:
                    request = replace(request, item=item)
            elif request.identity.item is None and (item := _request_item()) is not None:
                request = replace(request, identity=replace(request.identity, item=item))
        except ValueError as error:
            return refuse(str(error), checker=True)
    acquisition = _is_placement_control(request) or isinstance(request, (wire.AdmitRequest, wire.ServiceEstimateRequest, wire.LaunchRequest,
        wire.BuildHistoryRequest, wire.PlacementRequest, wire.PrerequisiteReport))
    retry = _ACQUISITION_RETRY.get() if acquisition else None
    owns_retry = retry is None
    if retry is None:
        limit = launch_wait_limit_seconds() if isinstance(request, wire.LaunchRequest) else None
        deadline = CLOCK.monotonic() + limit if limit is not None and limit > 0 else float("inf")
        retry = AcquisitionRetry(deadline, launch_without_wait=limit == 0)
    token = _ACQUISITION_RETRY.set(retry)
    try:
        from scripts.build_queue import admission_records as records
        if isinstance(configuration, ReadConfigurationAtUse):
            try:
                resolved = records.read_memory_config(report=False)
            except conf.Unusable as error:
                return refuse(str(error), checker=True)
        else:
            resolved = configuration
        if isinstance(request, wire.CallerCode):
            request = replace(request, code_version=LOADED_ADMISSION_CODE_VERSION)
        if report_refusal and isinstance(resolved, records.MemoryConfig):
            records.warn_configuration_diagnostics(resolved.diagnostics)
        if isinstance(request, (wire.AdmitRequest, wire.LaunchRequest, wire.ServiceEstimateRequest)):
            assert not isinstance(resolved, wire.CleanupTiming)
            reply = _run_admission(request, on_wait, refresh, attempt, retry, resolved, refuse)
        else:
            reply = _control_reply(request, retry, resolved, refuse)
        if (isinstance(request, (wire.AdmitRequest, wire.PlacementRequest))
                and isinstance(reply, (wire.Admitted, wire.Assignment, wire.LocalPlacementGranted))):
            pending_replacement.end_pending(request.run)
        if (isinstance(request, wire.PlacementRequest) and isinstance(reply, (wire.Assignment, wire.LocalPlacementGranted))
                and reply.item is None and request.identity.item is not None):
            reply = replace(reply, item=request.identity.item)
        if not report_refusal and not isinstance(reply, wire.Refused) and isinstance(resolved, records.MemoryConfig):
            records.warn_configuration_diagnostics(resolved.diagnostics)
        return reply
    except _QueueLeft:
        return LeftQueue()
    except _QueueUnreachable as error:
        if isinstance(request, status_wire.PlacementStatusRequest):
            raise PlacementStatusUnreachable(str(error)) from error
        if not owns_retry:
            raise
        return refuse(str(error))
    except conf.Unusable as error:
        if report_refusal:
            raise
        return refuse(str(error), checker=True)
    finally:
        _ACQUISITION_RETRY.reset(token)


def _unreachable(configuration: records.MemoryConfig | wire.AcquisitionTiming, *, holds_step: bool) -> _QueueUnreachable:
    reason = f"build queue unreachable for {_unreachable_duration(configuration.unreachable_limit_seconds)}"
    return _QueueUnreachable(f"{reason}; step stopped; cargo token given back" if holds_step else reason)


def _begin_unreachable(retry: AcquisitionRetry, configuration: records.MemoryConfig | wire.AcquisitionTiming) -> None:
    if retry.unreachable_deadline == float("inf"):
        retry.unreachable_deadline = CLOCK.monotonic() + configuration.unreachable_limit_seconds
        if not _continues_outage():
            duration = _unreachable_duration(configuration.unreachable_limit_seconds)
            print(f"build queue not reachable; trying for {duration}", file=sys.stderr)


@dataclass
class ReconnectNotice:
    pending: bool = False
    restart_reported: bool = False

    def disconnected(self, *, restarted: bool = False) -> None:
        self.pending = True
        if restarted and not self.restart_reported:
            print("admission service restarted; waiting again", file=sys.stderr)
            self.restart_reported = True

    def reached(self, reply: wire.Reply) -> bool:
        """Print the reconnect line once after a loss of contact; return whether it printed."""
        if not self.pending:
            return False
        self.pending = False
        reason = " ".join(_reconnect_wait_reason(reply).splitlines())
        print("queue reached again" + (f": {reason}" if reason else ""), file=sys.stderr, flush=True)
        return True


def _reconnect_wait_reason(reply: wire.Reply) -> str:
    wait = reply.wait if isinstance(reply, wire.PlacementWait) else reply
    if isinstance(wait, wire.Wait):
        return wait.text
    if isinstance(wait, wire.PlacementResourceWait):
        return f"waiting for {wait.resource}: {wait.reason}"
    if isinstance(wait, wire.PlacementEvidenceWait):
        return "waiting for host evidence"
    return ""


def _transport_failure(error: OSError, retry: AcquisitionRetry,
                       configuration: records.MemoryConfig | wire.AcquisitionTiming | wire.CleanupTiming,
                       *, bound_outage: bool) -> bool:
    restarted = isinstance(error, TransportUnavailable) or error.errno in (errno.ECONNRESET, errno.EPIPE)
    if bound_outage and not isinstance(configuration, wire.CleanupTiming) and (
            restarted or isinstance(error, (FileNotFoundError, ConnectionRefusedError, TimeoutError))):
        _begin_unreachable(retry, configuration)
    if not restarted:
        interval = (configuration.outage_notice_seconds if not isinstance(configuration, (wire.AcquisitionTiming, wire.CleanupTiming))
                    else configuration.silence_seconds)
        # A call that continues an outage has no earlier line in this process: it reads the last line time from the shell.
        last_line = _outage_last_line()
        due = (time.time() - last_line >= interval if last_line is not None
               else CLOCK.monotonic() - retry.last_outage_line >= interval)
        if due:
            reason = "no socket" if isinstance(error, FileNotFoundError) else "connect refused" if isinstance(error, ConnectionRefusedError) else str(error)
            print(f"admission service unavailable: {reason}; waiting again", file=sys.stderr)
            retry.last_outage_line = CLOCK.monotonic()
            if _no_retry is not None:
                _no_retry.noticed = time.time()
    return restarted


def _control_reply(request: wire.Request, retry: AcquisitionRetry,
                   configuration: records.MemoryConfig | wire.AcquisitionTiming | wire.CleanupTiming,
                   refuse: AdmissionRefusalHandler) -> CallReply:
    from scripts.build_queue import admission_records as records

    placement_control = _waits_for_live_service(request)
    generation_query = isinstance(request, wire.BuildHistoryRequest)
    bound_outage = isinstance(request, (wire.BuildHistoryRequest, wire.PlacementRequest, wire.PrerequisiteReport))
    if bound_outage:
        retry.start_leave_schedule(configuration.running_pass_seconds if isinstance(configuration, records.MemoryConfig)
                                   else configuration.reconnect_seconds)
    if not isinstance(configuration, wire.CleanupTiming) and (
            isinstance(configuration, wire.AcquisitionTiming) or placement_control):
        if retry.unreachable_deadline == float("inf"):
            retry.unreachable_deadline = CLOCK.monotonic() + configuration.unreachable_limit_seconds

    def deadline_reply(expired: DeadlineStop = AcquisitionDeadline.LAUNCH) -> wire.Refused:
        if expired is AcquisitionDeadline.UNREACHABLE:
            assert not isinstance(configuration, wire.CleanupTiming)
            if isinstance(configuration, records.MemoryConfig):
                from scripts.lib import limit_stops

                work = request.identity.step if isinstance(request, wire.PlacementRequest) else ""
                limit_stops.record(limit_stops.ConfigLimit("build_admission", "unreachable_limit_seconds"),
                                   configuration.unreachable_limit_seconds, work or type(request).__name__)
            raise _unreachable(configuration, holds_step=not placement_control)
        return wire.Refused(LAUNCH_WAIT_LIMIT_REASON) if generation_query else refuse(LAUNCH_WAIT_LIMIT_REASON, checker=True)

    last_valid = last_notice = CLOCK.monotonic()
    # A call after an outage hand-off prints the reconnect line when the queue answers.
    reconnect = ReconnectNotice(pending=_continues_outage())
    while True:
        if retry.left_queue():
            return LeftQueue()
        if (expired := retry.expired()) is not None:
            return deadline_reply(expired)
        try:
            interval = min(configuration.silence_seconds, configuration.reconnect_seconds) if generation_query else configuration.silence_seconds
            timeout = retry.bound(interval)
            with _connect(timeout) as connection:
                outgoing = wire.encode_request(request).encode()
                send_timeout = retry.bound(timeout)
                if (expired := retry.expired()) is not None:
                    return deadline_reply(expired)
                if send_timeout < timeout:
                    connection.settimeout(send_timeout)
                connection.sendall(outgoing)
                pending = bytearray()
                read_start = CLOCK.monotonic()
                while True:
                    # A build history try waits from its own start, so an old call still reads the answer.
                    deadline = (read_start + interval if generation_query
                                else max(last_valid, last_notice) + configuration.silence_seconds)
                    try:
                        line = _line(connection, pending, min(deadline, retry.deadline, retry.next_leave,
                                                             retry.unreachable_deadline))
                    except TimeoutError:
                        if CLOCK.monotonic() >= retry.next_leave:
                            if retry.left_queue():
                                return LeftQueue()
                            if CLOCK.monotonic() < min(deadline, retry.deadline, retry.unreachable_deadline):
                                continue
                        if (expired := retry.expired()) is not None:
                            return deadline_reply(expired)
                        if generation_query:
                            raise
                        if retry.launch_without_wait:
                            return deadline_reply()
                        _silence_notice(last_valid)
                        reconnect.disconnected()
                        last_notice = CLOCK.monotonic()
                        continue
                    reply = _parse_acquisition_reply(line, request)
                    if CLOCK.monotonic() > retry.deadline:
                        return deadline_reply()
                    _ = reconnect.reached(reply)
                    _end_outage()
                    retry.unreachable_deadline = (CLOCK.monotonic() + configuration.unreachable_limit_seconds
                        if isinstance(configuration, wire.AcquisitionTiming) else float("inf"))
                    if isinstance(reply, wire.Refused):
                        if generation_query or placement_control:
                            return reply
                        return refuse(reply.reason)
                    if isinstance(request, status_wire.PlacementStatusRequest):
                        if isinstance(reply, status_wire.PlacementStatusReply):
                            return reply
                        raise CheckerFailure("invalid placement status answer")
                    if placement_control:
                        if isinstance(reply, (wire.DispatchStatus, wire.FirstAuthorization, wire.Ok)):
                            return reply
                        raise CheckerFailure("invalid placement control answer")
                    if isinstance(request, wire.PlacementRequest):
                        if isinstance(reply, (wire.Assignment, wire.LocalPlacementGranted, wire.PlacementWait, wire.DispatchStatus)):
                            return reply
                        raise CheckerFailure("invalid placement answer")
                    if generation_query:
                        if retry.left_queue():
                            return LeftQueue()
                        if isinstance(reply, wire.BuildHistoryReply):
                            return reply
                        if isinstance(reply, wire.Wait):
                            read_start = CLOCK.monotonic()
                            continue
                        raise CheckerFailure("invalid build history generation answer")
                    if isinstance(request, wire.MachinePermissionRequest):
                        # The service saves the permission, then answers with its end (builds 17:50, the producer's allow-machines).
                        if isinstance(reply, wire.MachinePermissionGranted):
                            return reply
                        raise CheckerFailure("invalid machine permission answer")
                    if isinstance(reply, wire.Ok):
                        return reply
                    raise CheckerFailure("invalid admission answer")
        except CheckerFailure as error:
            reason = str(error) or "checker returned an error"
            return wire.Refused(reason) if generation_query else refuse(reason, checker=True)
        except OSError as error:
            if placement_control and isinstance(error, (FileNotFoundError, ConnectionRefusedError)):
                reason = "no socket" if isinstance(error, FileNotFoundError) else "connect refused"
                if isinstance(request, status_wire.PlacementStatusRequest):
                    raise PlacementStatusUnreachable(reason) from error
                raise wire.AdmissionUnavailable(reason) from error
            if retry.launch_without_wait:
                return deadline_reply()
            if (expired := retry.expired()) is not None:
                return deadline_reply(expired)
            restarted = _transport_failure(error, retry, configuration, bound_outage=bound_outage)
            if restarted or bound_outage:
                reconnect.disconnected(restarted=restarted)
            if restarted:
                continue
            outage: _NoRetry | None = _no_retry
            if (outage is not None and bound_outage
                    and not isinstance(configuration, wire.CleanupTiming)):
                since: float = outage.since if outage.since is not None else time.time()
                if time.time() - since >= configuration.unreachable_limit_seconds:
                    return deadline_reply(AcquisitionDeadline.UNREACHABLE)
                noticed: float = outage.noticed if outage.noticed is not None else since
                # The first line of an outage prints before since is read; the outage starts at that line.
                raise OutageHandOff(min(since, noticed), configuration.reconnect_seconds, noticed)
            CLOCK.sleep(retry.bound(configuration.reconnect_seconds))


@dataclass
class CheckerRetry:
    reason: str = ""
    deadline: float = math.inf
    next_attempt: float = math.inf

    def fail(self, error: Exception, interval: float, limit: float) -> None:
        self.reason = str(error) or "checker returned an error"
        if self.deadline == math.inf:
            now = CLOCK.monotonic()
            self.deadline = now + limit
            self.next_attempt = now + interval

    def clear(self) -> None:
        self.deadline = self.next_attempt = math.inf

    def report(self, interval: float) -> None:
        self.next_attempt = CLOCK.monotonic() + interval
        print(f"memory admission check failed ({self.reason}); trying again, the step keeps its place", file=sys.stderr)


def _refresh_request(request: AdmissionRequest, refresh: Callable[[], wire.AdmitRequest | wire.LaunchRequest] | None,
                     refreshing: EstimateRefresh) -> AdmissionRequest:
    if isinstance(request, wire.ServiceEstimateRequest):
        return request
    if refresh is None:
        raise CheckerFailure("estimate cannot be refreshed")
    return replace(_refreshed(request, refresh, refreshing=refreshing), code_version=LOADED_ADMISSION_CODE_VERSION)


@dataclass(frozen=True)
class RetryAfterRelease:
    request: wire.AdmitRequest


type AdmissionCompletion = DeadlineStop | LeftQueue | _QueueUnreachable | None
type AdmissionResult = AdmissionReply | LeftQueue | RetryAfterRelease


def _run_admission(request: AdmissionRequest, on_wait: Callable[[wire.Wait], None],
                   refresh: Callable[[], wire.AdmitRequest | wire.LaunchRequest] | None,
                   attempt: Callable[[], None], retry: AcquisitionRetry,
                   configuration: records.MemoryConfig | wire.AcquisitionTiming,
                   refuse: AdmissionRefusalHandler) -> AdmissionReply | LeftQueue:
    while True:
        result = _acquire(request, on_wait, refresh, attempt, retry, configuration, refuse)
        if not isinstance(result, RetryAfterRelease):
            return result
        request = result.request


def _acquire(request: AdmissionRequest, on_wait: Callable[[wire.Wait], None],
             refresh: Callable[[], wire.AdmitRequest | wire.LaunchRequest] | None,
             attempt: Callable[[], None], retry: AcquisitionRetry,
             configuration: records.MemoryConfig | wire.AcquisitionTiming,
             refuse: AdmissionRefusalHandler) -> AdmissionResult:
    retry_request: wire.AdmitRequest | None = None
    cause: AdmissionCompletion = None
    checker = CheckerRetry()
    with AdmissionResources(DefaultSelector()) as resources:
        sockets = resources.sockets
        try:
            request, cause = _wait_for_admission_reply(
                sockets, request, on_wait, refresh, attempt, retry, checker, configuration)
        except _QueueLeft:
            cause = LeftQueue()
        except _QueueUnreachable as error:
            cause = error
        except BaseException as error:
            resources.failed(error, "acquisition")

        sockets.drain(request)
        answer = sockets.terminal()
        if isinstance(answer, (wire.Admitted, wire.LaunchAdmitted)) and not isinstance(cause, LeftQueue) and resources.abort is None:
            try:
                if isinstance(attempt, AdmissionHoldCheck):
                    if not attempt.admits() and isinstance(answer, wire.Admitted):
                        if not isinstance(request, wire.AdmitRequest):
                            raise CheckerFailure("grant does not match admission request")
                        retry_request = request
                else:
                    attempt()
            except _QueueLeft:
                cause = LeftQueue()
            else:
                if retry_request is None:
                    resources.keep = answer

    if resources.refusal is not None:
        return resources.refusal
    if resources.keep is not None:
        return resources.keep
    if retry_request is not None:
        if (expired := retry.expired(checker)) is not None:
            cause = expired
        if cause is None:
            return RetryAfterRelease(replace(retry_request, episode=uuid.uuid4().hex))
    if isinstance(cause, LeftQueue):
        return cause
    if isinstance(answer, wire.Refused):
        return refuse(answer.reason, checker=True)
    if cause is AcquisitionDeadline.LAUNCH:
        return refuse(LAUNCH_WAIT_LIMIT_REASON, checker=True)
    if cause is AcquisitionDeadline.UNREACHABLE:
        from scripts.build_queue import admission_records as records

        if isinstance(configuration, records.MemoryConfig):
            from scripts.lib import limit_stops

            work = request.job if isinstance(request, wire.ServiceEstimateRequest) else request.identity.step
            limit_stops.record(limit_stops.ConfigLimit("build_admission", "unreachable_limit_seconds"),
                               configuration.unreachable_limit_seconds, work or type(request).__name__)
        raise _unreachable(configuration, holds_step=True)
    if isinstance(cause, _QueueUnreachable):
        raise cause
    assert isinstance(cause, CheckerFailure)
    return refuse(str(cause) or "checker returned an error", checker=True)


def _wait_for_admission_reply(sockets: AcquisitionSockets, initial_request: AdmissionRequest,
                              on_wait: Callable[[wire.Wait], None],
                              refresh: Callable[[], wire.AdmitRequest | wire.LaunchRequest] | None,
                              attempt: Callable[[], None], retry: AcquisitionRetry, checker: CheckerRetry,
                              configuration: records.MemoryConfig | wire.AcquisitionTiming
                              ) -> tuple[AdmissionRequest, AdmissionCompletion]:
    from scripts.build_queue import admission_records as records

    request: AdmissionRequest = initial_request
    interval = configuration.reconnect_seconds
    silence = configuration.silence_seconds
    retry.start_leave_schedule(configuration.running_pass_seconds if isinstance(configuration, records.MemoryConfig) else interval)
    failure_limit = _whole_seconds("BUILDLOG_MEM_CHECK_RETRY_S", 60)
    last_valid = last_notice = reconnect_at = CLOCK.monotonic()
    if isinstance(configuration, wire.AcquisitionTiming) and retry.unreachable_deadline == math.inf:
        retry.unreachable_deadline = last_valid + configuration.unreachable_limit_seconds
    had_wait = estimate_pending = False
    reconnect = ReconnectNotice()
    waiting_callback: tuple[socket.socket, wire.Wait] | None = None
    refreshing: EstimateRefresh | None = None
    refreshed_write: tuple[socket.socket, AdmissionRequest] | None = None
    answered_expiry = -math.inf
    lookup_id = 0
    history_request = wire.BuildHistoryRequest(code_version=LOADED_ADMISSION_CODE_VERSION)

    def fail_history(error: Exception) -> None:
        assert refreshing is not None and isinstance(refreshing.history, HistoryPending)
        # Keep the socket's lookup ID so a late reply cannot satisfy a new lookup.
        refreshing.history = None
        checker.fail(error, interval, failure_limit)

    def transport_failed(error: OSError) -> None:
        _begin_unreachable(retry, configuration)
        restarted = _transport_failure(error, retry, configuration, bound_outage=False)
        reconnect.disconnected(restarted=restarted)

    if (expired := retry.expired()) is not None:
        return request, expired
    if not isinstance(attempt, AdmissionHoldCheck):
        attempt()

    checker_due = False

    def deadline_limit() -> DeadlineStop | None:
        pending_check = waiting_callback is not None or (
            refreshing is not None and not isinstance(refreshing.history, HistoryPending))
        due = checker_due or pending_check and checker.next_attempt <= CLOCK.monotonic()
        return retry.expired(checker, checker_due=due)

    def check_failed(error: Exception) -> DeadlineStop | None:
        if (expired := deadline_limit()) is not None:
            return expired
        if not had_wait:
            return CheckerFailure(str(error))
        sockets.drain(request)
        if sockets.terminal() is None:
            checker.fail(error, interval, failure_limit)
        return None

    while True:
        checker_due = False
        if sockets.terminal() is None:
            sockets.drain(request)
        if refreshed_write is not None:
            written_peer, written_request = cast(tuple[socket.socket, AdmissionRequest], refreshed_write)
            stream = sockets.streams[written_peer]
            if not stream.outgoing:
                assert refreshing is not None
                answered_expiry = refreshing.estimated_at
                request = written_request
                refreshing = None
                refreshed_write = None
                checker.clear()
            elif stream.error is not None:
                refreshing = None
                refreshed_write = None

        if (answer := sockets.terminal()) is not None:
            # A wait that arrived in the same read as the answer is the first answer after a reconnect.
            owner_stream = sockets.streams.get(sockets.owner) if sockets.owner is not None else None
            replies = owner_stream.replies if owner_stream is not None else ()
            _ = reconnect.reached(next((reply for reply in replies if isinstance(reply, wire.Wait)), answer))
            return request, None
        if retry.launch_without_wait and any(stream.error is not None for stream in sockets.streams.values()):
            return request, AcquisitionDeadline.LAUNCH

        now = CLOCK.monotonic()
        for peer, error in sockets.prune():
            if refreshing is not None and isinstance(refreshing.history, HistoryPending) and refreshing.history.connection is peer:
                fail_history(error)
            if peer is sockets.owner or not sockets.streams:
                transport_failed(error)
                delay = interval if sockets.streams or estimate_pending else 0.0
                reconnect_at = now + delay

        message = sockets.next_reply()
        if message is not None and message[0] is sockets.owner and isinstance(message[1], wire.Wait):
            wait = message[1]
            _ = reconnect.reached(wait)
            last_valid = last_notice = now
            if refreshing is None or sockets.streams[message[0]].history_lookup is None:
                reconnect_at = math.inf
            cause = wait.reason.cause if isinstance(wait.reason, records.HeadAdmissionStatus) else wait.reason
            if not estimate_pending or not isinstance(cause, (records.EstimateExpired, records.ReadingUnavailable)):
                retry.unreachable_deadline = (now + configuration.unreachable_limit_seconds
                    if isinstance(configuration, wire.AcquisitionTiming) else math.inf)

        expired = deadline_limit()
        if expired is AcquisitionDeadline.LAUNCH or retry.launch_without_wait and had_wait:
            return request, AcquisitionDeadline.LAUNCH
        if now >= retry.next_leave:
            if retry.left_queue():
                return request, LeftQueue()
            continue
        if expired is not None:
            return request, expired
        history = refreshing.history if refreshing is not None else None

        if (isinstance(history, HistoryPending) and now >= history.deadline
                and (message is None or message[0] is not history.connection or isinstance(message[1], wire.Wait))):
            fail_history(CheckerFailure("no build history generation answer"))
            _begin_unreachable(retry, configuration)
            reconnect.disconnected()
            if len(sockets.streams) == 1:
                reconnect_at = min(reconnect_at, now)
            continue

        notice_at = max(last_valid, last_notice) + silence if sockets.streams else math.inf
        if now >= notice_at:
            if retry.launch_without_wait:
                return request, AcquisitionDeadline.LAUNCH
            _silence_notice(last_valid)
            last_notice = now
            _begin_unreachable(retry, configuration)
            reconnect.disconnected()
            if len(sockets.streams) == 1 and reconnect_at == math.inf:
                reconnect_at = now

        if reconnect_at <= now:
            if len(sockets.streams) < 2:
                if (expired := deadline_limit()) is not None:
                    return request, expired
                if isinstance(attempt, AdmissionHoldCheck) and not attempt.admits():
                    reconnect_at = CLOCK.monotonic() + interval
                else:
                    try:
                        if (expired := sockets.open(request, deadline_limit)) is not None:
                            return request, expired
                    except OSError as error:
                        if retry.launch_without_wait:
                            return request, AcquisitionDeadline.LAUNCH
                        transport_failed(error)
                        reconnect_at = now + interval
                    else:
                        reconnect_at = math.inf
                        if len(sockets.streams) == 1:
                            last_notice = now
                            answered_expiry = -math.inf
                        if isinstance(history, HistoryPending):
                            fail_history(CheckerFailure("build history connection replaced"))
            else:
                reconnect_at = math.inf
            # Give the selector a write opportunity after the connection is registered.
            sockets.poll(request, 0, deadline_limit)
            continue

        deadline = min(notice_at, retry.deadline, retry.next_leave, retry.unreachable_deadline,
                       reconnect_at, checker.next_attempt, checker.deadline,
                       history.deadline if isinstance(history, HistoryPending) else math.inf)
        if message is not None:
            try:
                peer, reply = message
                stream = sockets.streams[peer]
                _ = stream.replies.popleft()
                if isinstance(reply, wire.Wait):
                    wait_cause = reply.reason.cause if isinstance(reply.reason, records.HeadAdmissionStatus) else reply.reason
                    if peer is sockets.owner and isinstance(wait_cause, records.ReadingUnavailable):
                        raise CheckerFailure(wait_cause.reason)
                    had_wait = True
                    if retry.launch_without_wait:
                        continue
                    records.warn_configuration_diagnostics(reply.snapshot.diagnostics)
                    if peer is sockets.owner:
                        if isinstance(wait_cause, records.EstimateExpired):
                            if wait_cause.estimated_at <= answered_expiry or refreshing is not None:
                                continue
                            estimate_pending = True
                            refreshing = EstimateRefresh(wait_cause.estimated_at)
                        else:
                            estimate_pending = False
                            if refreshing is None:
                                checker.clear()
                    waiting_callback = (peer, reply)
                elif (isinstance(history, HistoryPending) and history.connection is peer
                      and stream.history_lookup == history.lookup_id):
                    if isinstance(reply, wire.BuildHistoryReply) and reply.generation >= 0:
                        stream.history_lookup = None
                        assert refreshing is not None
                        refreshing.history = HistoryDone(records.BuildHistoryGeneration(reply.generation))
                    else:
                        fail_history(reply if isinstance(reply, CheckerFailure)
                                     else CheckerFailure("invalid build history generation answer"))
                        reconnect_at = min(reconnect_at, now + interval)
                    continue
                elif isinstance(reply, (wire.BuildHistoryReply, CheckerFailure)) and stream.history_lookup is not None:
                    continue
                elif isinstance(history, HistoryPending) and history.connection is not peer:
                    continue
                else:
                    raise reply if isinstance(reply, CheckerFailure) else CheckerFailure("invalid admission answer")
            except CheckerFailure as error:
                if (expired := check_failed(error)) is not None:
                    return request, expired
                continue

        if (expired := deadline_limit()) is not None:
            return request, expired
        if checker.next_attempt <= now:
            checker_due = True
            checker.report(interval)
            if (expired := deadline_limit()) is not None:
                return request, expired
        elif checker.deadline < math.inf:
            if message is None:
                sockets.poll(request, max(0.0, deadline - CLOCK.monotonic()), deadline_limit)
            continue

        if waiting_callback is not None:
            callback_peer, waiting = waiting_callback
            on_wait(waiting)
            if (expired := deadline_limit()) is not None:
                return request, expired
            waiting_callback = None
            if callback_peer is sockets.owner and refreshing is None:
                checker.clear()
            continue

        peer = sockets.owner
        stream = sockets.streams.get(peer) if peer is not None else None
        # Wait confirms that the service read the preceding admission request.
        if (refreshing is not None and refreshed_write is None and not isinstance(history, HistoryPending)
                and peer is not None and stream is not None and stream.error is None
                and stream.received_wait and not stream.outgoing
                and (stream.history_lookup is None or isinstance(history, HistoryDone))):
            try:
                updated = _refresh_request(request, refresh, refreshing)
            except _HistoryNeeded:
                sockets.drain(request)
                if sockets.terminal() is None and stream.error is None:
                    if (expired := sockets.send(peer, history_request, deadline_limit)) is not None:
                        return request, expired
                    lookup_id += 1
                    refreshing.history = HistoryPending(lookup_id, peer, CLOCK.monotonic() + interval)
                    stream.history_lookup = lookup_id
            except (_QueueLeft, _QueueUnreachable):
                raise
            except Exception as error:
                if (expired := check_failed(error)) is not None:
                    return request, expired
            else:
                sockets.drain(request)
                if sockets.terminal() is None and stream.error is None:
                    if (expired := sockets.send(peer, updated, deadline_limit)) is not None:
                        return request, expired
                    refreshed_write = (peer, updated)
                    sockets.poll(request, 0, deadline_limit)
            continue

        if message is not None:
            continue
        sockets.poll(request, max(0.0, deadline - CLOCK.monotonic()), deadline_limit)


def _unreachable_duration(seconds: float) -> str:
    return f"{seconds / 60:g} min" if seconds % 60 == 0 else f"{seconds:g} s"


def admit(request: wire.AdmitRequest, on_wait: Callable[[wire.Wait], None],
          refresh: Callable[[], wire.AdmitRequest], *,
          _attempt: Callable[[], None] = _no_attempt_hook) -> wire.Admitted | wire.Refused | LeftQueue:
    return cast(wire.Admitted | wire.Refused | LeftQueue, _call(request, on_wait, refresh, attempt=_attempt))


def launch(request: wire.LaunchRequest, on_wait: Callable[[wire.Wait], None],
           refresh: Callable[[], wire.LaunchRequest]) -> wire.LaunchAdmitted | wire.Refused | LeftQueue:
    return cast(wire.LaunchAdmitted | wire.Refused | LeftQueue, _call(request, on_wait, refresh))


def _first_request_wait[Request, Reply](launching: bool, refresh: Callable[[], Request],
                                        wait: Callable[[Request], Reply]) -> Reply | wire.Refused | LeftQueue:
    """Build the first request inside the retry schedule that its refreshes use."""
    limit = launch_wait_limit_seconds() if launching else None
    deadline = CLOCK.monotonic() + limit if limit is not None and limit > 0 else float("inf")
    token = _ACQUISITION_RETRY.set(AcquisitionRetry(deadline, launch_without_wait=limit == 0))
    try:
        try:
            request = refresh()
        except (_QueueLeft, _QueueUnreachable):
            raise
        except Exception as error:
            return _refused(str(error) or "checker returned an error", checker=True)
        return wait(request)
    except _QueueLeft:
        return LeftQueue()
    except _QueueUnreachable as error:
        return _refused(str(error))
    finally:
        _ACQUISITION_RETRY.reset(token)


def wait_for_admission(refresh: Callable[[], wire.AdmitRequest], on_wait: Callable[[wire.Wait], None], *,
                       attempt: Callable[[], None] = _no_attempt_hook) -> wire.Admitted | wire.Refused | LeftQueue:
    """Wait for a step or program reservation. Only queue_place calls this."""
    return _first_request_wait(False, refresh, lambda request: admit(request, on_wait, refresh, _attempt=attempt))


def wait_for_launch(refresh: Callable[[], wire.LaunchRequest],
                    on_wait: Callable[[wire.Wait], None]) -> wire.LaunchAdmitted | wire.Refused | LeftQueue:
    """Wait for a launch start, which has no reservation. Only queue_place calls this."""
    return _first_request_wait(True, refresh, lambda request: launch(request, on_wait, refresh))


def _silence_notice(last_valid: float) -> None:
    from scripts.lib.user_zone import user_zone
    since = datetime.fromtimestamp(CLOCK.now() - (CLOCK.monotonic() - last_valid), user_zone()).strftime("%H:%M")
    print(f"admission service not answering since {since}", file=sys.stderr)


def _mutation(request: wire.ReleaseRequest | wire.WidthRequest | wire.TokenWaitRequest,
              configuration: records.MemoryConfig | wire.CleanupTiming | ReadConfigurationAtUse = READ_CONFIGURATION_AT_USE) -> wire.Ok | wire.Refused:
    return cast(wire.Ok | wire.Refused, _call(request, lambda waiting: None, configuration=configuration))


def request_id() -> str:
    """Keep replay identities inside the connecting account's namespace."""
    return f"uid:{os.getuid()}:{uuid.uuid4().hex}"


def service_admit(request: wire.ServiceEstimateRequest, on_wait: Callable[[wire.Wait], None],
                  timing: wire.AcquisitionTiming = wire.PROTOCOL_ACQUISITION_TIMING
                  ) -> wire.Admitted | wire.Refused | LeftQueue:
    reply = _call(request, on_wait, configuration=timing)
    if isinstance(reply, (wire.Admitted, wire.Refused, LeftQueue)):
        return reply
    return wire.Refused("invalid service estimate answer")


def release(reservation: str, status: int, configuration: records.MemoryConfig | wire.CleanupTiming,
            ending: wire.ReleaseEnding = "result") -> wire.Ok | wire.Refused:
    return _mutation(wire.ReleaseRequest(request_id(), reservation, status, ending), configuration)


def width(reservation: str, width: int) -> wire.Ok | wire.Refused:
    return _mutation(wire.WidthRequest(request_id(), reservation, width))


def move_queue(request: wire.QueueMoveRequest | wire.QueueUndoRequest, timeout: float
               ) -> wire.QueueMoved | wire.QueueMoveConflict | wire.Refused:
    """Submit one console move with a bounded response time."""
    deadline = CLOCK.monotonic() + timeout
    with _connect(timeout) as connection:
        connection.sendall(wire.encode_request(request).encode())
        reply = wire.parse_reply(_line(connection, bytearray(), deadline), request)
    if isinstance(reply, (wire.QueueMoved, wire.QueueMoveConflict, wire.Refused)):
        return reply
    raise CheckerFailure("invalid queue move answer")


def end_kept_place(kept_id: str, actor: str, words: str) -> wire.Ok | wire.Refused:
    """End one kept place; the service records the actor and the words (List 1010)."""
    return cast(wire.Ok | wire.Refused, _call(wire.KeptPlaceEndRequest(uuid.uuid4().hex, kept_id, actor, words),
                                              lambda waiting: None))


def withdraw_run(run: RunNumber, unit: str) -> wire.Ok | wire.Refused:
    """Remove one waiting run of the unit from the line (List 590)."""
    return cast(wire.Ok | wire.Refused, _call(wire.RunWithdrawRequest(uuid.uuid4().hex, run, unit),
                                              lambda waiting: None, report_refusal=False))


def reload_service(session: str, words: str) -> wire.Ok | wire.Refused:
    """Ask the service to reload in place; only a producer or a showrunner session can (List 1066)."""
    return cast(wire.Ok | wire.Refused, _call(wire.ServiceReloadRequest(uuid.uuid4().hex, session, words),
                                              lambda waiting: None, report_refusal=False))


def _view_after_reload() -> records.QueueRead | wire.CloudQueueRead:
    """Read the queue from the new service, which answers only when it is ready."""
    from scripts.build_queue import admission_protocol as wire, admission_records as records

    configuration = records.read_memory_config()
    deadline = CLOCK.monotonic() + configuration.unreachable_limit_seconds
    while True:
        try:
            return view()
        except wire.AdmissionUnavailable:
            if CLOCK.monotonic() >= deadline:
                raise
            CLOCK.sleep(configuration.query_timeout_seconds)


def _print_reload(words: str | wire.WordsNotGiven) -> int:
    """Reload the service, then show the reload time and the queue counts before and after it."""
    from scripts.build_queue import admission_records as records
    from scripts.lib import user_zone
    from scripts.production import staff

    if isinstance(words, wire.WordsNotGiven) or not words.strip():
        print('Refused: a reload needs the reason in words, for example /build:reload "AWS reads stuck since 10:56".',
              file=sys.stderr)
        return 2
    before = view().view
    asked = datetime.now(UTC)
    started = CLOCK.monotonic()
    session = records.queue_command_actor()
    answer = reload_service(session, words)
    if isinstance(answer, wire.Refused):
        print(f"Refused: {answer.reason}.", file=sys.stderr)
        return 2
    # The old process answers nothing after it accepts the reload, so this answer comes from the new code.
    after = _view_after_reload().view
    seconds = CLOCK.monotonic() - started
    zone = user_zone.user_zone()
    revision = subprocess.run(["git", "-C", str(Path(__file__).resolve().parents[2]), "rev-parse", "--short=10", "HEAD"],
                              capture_output=True, text=True, check=False,
                              timeout=records.read_memory_config().query_timeout_seconds).stdout.strip() or "unavailable"
    try:
        row = staff.local_snapshot().by_member_reference(session)
    except staff.StaffUnreadable:
        row = None
    actor = session if row is None else row.name
    waiting = f"Waiting runs: {len(before.waiting)} before, {len(after.waiting)} after."
    running = f"Running runs: {len(before.running)} before, {len(after.running)} after."
    print(f'Reload requested by {actor} at {asked.astimezone(zone).strftime("%H:%M:%S %Z")}: "{words.strip()}".')
    print(f"The service reloaded in {seconds:.1f} s (revision {revision}).")
    print(f"{waiting} {running}")
    return 0


def allow_machine(member: str, machine: str, until: float, words: str) -> wire.MachinePermissionGranted | wire.Refused:
    """Ask the service to pin the next run of one staff member to one machine; only a producer can (List 2602)."""
    return cast(wire.MachinePermissionGranted | wire.Refused,
                _call(wire.MachinePermissionRequest(uuid.uuid4().hex, member, machine, until, words),
                      lambda waiting: None, report_refusal=False))


def permission_end(clock_time: str, now: datetime) -> datetime | None:
    """HH:MM today or YYYY-MM-DD HH:MM in the user's zone, or None when the text is not such a time."""
    day, _, time_of_day = clock_time.strip().rpartition(" ")
    try:
        hour, minute = (int(part) for part in time_of_day.split(":"))
        end = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if day:
            end = datetime.combine(date.fromisoformat(day.strip()), end.timetz())
    except ValueError:
        return None
    return end


def _print_machine_permission(member: str, machine: str, until: str, words: str) -> int:
    """Give the permission, then say whose next run goes to which machine and when an unused permission ends."""
    from scripts.lib import user_zone

    end = permission_end(until, datetime.now(user_zone.user_zone()))
    if end is None:
        print(f"Refused: --until needs HH:MM or YYYY-MM-DD HH:MM in the user's zone, not {until}.", file=sys.stderr)
        return 2
    if end <= datetime.now(user_zone.user_zone()):
        print(f"Refused: --until {until} is in the past; give a later time, or a date and a time.", file=sys.stderr)
        return 2
    answer = allow_machine(member, machine, end.timestamp(), words)
    if isinstance(answer, wire.Refused):
        print(f"Refused: {answer.reason}.", file=sys.stderr)
        return 2
    ends = datetime.fromtimestamp(answer.until, UTC).astimezone(user_zone.user_zone()).strftime("%Y-%m-%d %H:%M %Z")
    print(f"Allowed: the next run of {answer.member} goes to {answer.machine}. "
          + f"The permission ends at {ends} if no run uses it.")
    return 0


def token_wait(reservation: str, configuration: records.MemoryConfig | wire.CleanupTiming) -> wire.Ok | wire.Refused:
    return _mutation(wire.TokenWaitRequest(request_id(), reservation), configuration)


def wait_reasons(result: records.AdmissionWaitSnapshot) -> tuple[str, ...]:
    """Describe why admission holds, without treating changing samples as a new reason."""
    from scripts.build_queue import admission_records as records
    cause = result.head_reason.cause if isinstance(result.head_reason, records.HeadAdmissionStatus) else result.head_reason
    if isinstance(cause, records.MemoryPressure) and cause.condition == "some":
        return ("some memory pressure",)
    if isinstance(cause, records.BehindHead):
        return (records.blocking_waiter_text(snapshot_codec.select_queue_name(cause.head_name)),)
    if isinstance(cause, records.ReadyForAdmission):
        return ("admission refresh",)
    return (records.reason_phrase(cause, ()),)


def memory_safety_floor_text(reserve: int) -> str:
    from scripts.build_queue.admission_records import GIB

    return f"memory safety floor ({reserve / GIB:.1f} GiB)"


@dataclass(frozen=True)
class UnseenWaitHolder:
    pass


@dataclass(frozen=True)
class QueuedPlacementEpisode:
    episode: str


@dataclass(frozen=True)
class PlacementWaitNotice:
    started: float
    last_reasons: tuple[str, ...]
    last_position: int
    last_reply: wire.Wait | wire.PlacementResourceWait | wire.PlacementEvidenceWait
    elapsed_memory_seconds: float = 0.0
    provider_diagnostics: tuple[placement.BusyProviderDiagnostic, ...] = ()
    sampled_at: float | None = None
    episode: str = ""
    exclusion_line: str = ""
    named_wait: str = ""


def first_hana_image_notice() -> bool:
    """Share the notice with other clients that use the same verify run folder."""
    hold_wait_file = os.environ.get("BUILDLOG_HOLD_WAITER_FILE") or os.environ.get("BUILDLOG_HOLD_WAIT_FILE", "")
    if hold_wait_file:
        try:
            with Path(hold_wait_file).with_name("hana-image-stale").open("x"):
                pass
        except FileExistsError:
            return False
        except OSError:
            pass
    return True


def team_runs_lines(view: records.QueueView, run: wire.RunIdentity, proc_root: Path) -> list[str]:
    """Name the other waiting runs of this run's unit and repository, and how to combine or withdraw them (List 590)."""
    from scripts.build_queue import admission_records as records
    from scripts.build_queue.scope_activity import LiveBuildRun

    places: dict[tuple[int, str], tuple[int, records.WaitingStep]] = {}
    for place, step in enumerate(view.waiting, start=1):
        if isinstance(step.run, LiveBuildRun):
            _ = places.setdefault((step.run.pid, step.run.start_time), (place, step))
    own = places.get((run.pid, run.start_time))
    if own is None or not own[1].unit:
        return []
    own_place, mine = own
    team = [(place, step, process_run_number(pid, proc_root)) for (pid, _), (place, step) in places.items()
            if step.unit == mine.unit and step.project == mine.project]
    numbers = [number for _, _, number in team]
    # The view also has a running step for the process of each waiting run.
    granted = {process_run_number(owner.pid, proc_root) for step in view.running for owner in (step.run, step.owner_run)
               if isinstance(owner, LiveBuildRun) and (owner.pid, owner.start_time) not in places}
    others = [member for member in team if member[0] != own_place]
    if not others:
        return []
    runs = "run" if len(others) == 1 else "runs"
    lines = [f"{mine.unit} has {len(others)} other waiting {runs}; the line holds {len(view.waiting)} waiting steps."]
    for place, step, number in others:
        job = records.run_job_name(step.job, step.verify) or step.step
        name = number.text if isinstance(number, RunNumber) else "with no number"
        line = f"  Run {name}: {job}, place {place}."
        # The service refuses a number that two waiting runs have, or that a run with a grant has.
        if isinstance(number, RunNumber) and numbers.count(number) == 1 and number not in granted:
            line += f" Submit with --replace {name} to keep place {min(place, own_place)}."
        lines.append(line)
    if any(isinstance(number, RunNumber) for _, _, number in others):
        lines.append("Remove a waiting run with: queue_place.py withdraw <run number>.")
    return lines


@dataclass(frozen=True)
class NoTeamRunsHint:
    """This wait names no other runs of its unit."""

    def __call__(self) -> list[str]:
        return []


NO_TEAM_RUNS_HINT = NoTeamRunsHint()


@dataclass(frozen=True)
class TeamRunsHint:
    """At the first wait of a submitted run, name the other waiting runs of its unit (List 590)."""
    run: wire.RunIdentity
    proc_root: Path = process_stat.PROC_ROOT

    def __call__(self) -> list[str]:
        from scripts.lint.memory_admit import gpu_floor_waits

        try:
            reading = view()
        except (wire.AdmissionUnavailable, OSError, ValueError):
            return []
        outside_line = gpu_floor_waits(reading)
        waiting = tuple(step for step in reading.view.waiting if (step.pid, step.since) not in outside_line)
        return team_runs_lines(replace(reading.view, waiting=waiting), self.run, self.proc_root)


@dataclass(frozen=True)
class TerminalOutput[Data: (str, bytes)]:
    """Close the status line before a write to the terminal."""

    stream: IO[Data]
    end_status: Callable[[], None]

    def write(self, data: Data) -> int:
        if data:
            self.end_status()
        return self.stream.write(data)

    def writelines(self, lines: Iterable[Data]) -> None:
        for line in lines:
            _ = self.write(line)

    def fileno(self) -> int:
        self.end_status()
        return self.stream.fileno()

    @property
    def buffer(self) -> TerminalOutput[bytes]:
        return TerminalOutput(cast(IO[bytes], getattr(self.stream, "buffer")), self.end_status)

    def __getattr__(self, name: str) -> object:
        return cast(object, getattr(self.stream, name))


def _status_stderr() -> IO[str]:
    """Give status updates access to stderr through the status line owner."""
    stream = cast("TextIO | TerminalOutput[str]", sys.stderr)
    return stream.stream if isinstance(stream, TerminalOutput) else stream


@dataclass
class WaitOutput:
    started: float = field(default_factory=lambda: CLOCK.monotonic())
    deadline_reached: bool = False
    held: bool = False
    last_reasons: tuple[str, ...] = ()
    exclusion_line: str = ""
    # The last wait for one machine that has its own words; a different line ends it.
    named_wait: str = ""
    last_position: int = 0
    last_holder: records.WaitHolder | UnseenWaitHolder = field(default_factory=UnseenWaitHolder)
    on_event: Callable[[str], None] = field(default=lambda _event: None)
    last_resource: wire.PlacementResourceWait | wire.PlacementEvidenceWait = field(default_factory=wire.PlacementEvidenceWait)
    elapsed_memory_seconds: float = 0.0
    last_provider_diagnostics: tuple[placement.BusyProviderDiagnostic, ...] = ()
    last_disk_exclusions: tuple[str, ...] = ()
    announced_retries: set[str] = field(default_factory=set)
    announced_hana_image_stale: bool = False
    status_open: bool = False
    local_reason: str = field(default_factory=lambda: os.environ.get("BUILD_QUEUE_LOCAL_REASON", ""))
    # The last reply says that the run's Mac permission has no effect (List 6427).
    permission_text: str = ""
    team_hint: TeamRunsHint | NoTeamRunsHint = NO_TEAM_RUNS_HINT
    team_shown: bool = False

    def place_text(self) -> str:
        """Say why the run waits for natedev or does not use its permission, or nothing."""
        local = f"runs on natedev: {self.local_reason}" if self.local_reason else ""
        # The exclusion line can name the permission already.
        permission = "" if self.permission_text in self.exclusion_line else self.permission_text
        return "; ".join(text for text in (local, permission) if text)

    def terminal_stream(self, stream: TextIO) -> TextIO:
        """Keep the stream interface and close the status line before writes."""
        return cast(TextIO, cast(object, TerminalOutput(stream, self.end_status)))

    @contextmanager
    def placement_wait(self) -> Generator[None]:
        """Keep the status line open only until output or the end of the placement wait."""
        if not sys.stderr.isatty():
            yield
            return
        stderr = self.terminal_stream(sys.stderr)
        stdout = self.terminal_stream(sys.stdout) if sys.stdout.isatty() else sys.stdout
        with redirect_stderr(stderr), redirect_stdout(stdout):
            try:
                yield
            finally:
                self.end_status()

    def retry_notices(self, notices: tuple[placement.ProviderRetryNotice, ...], *, placement_events: bool) -> None:
        for retry in notices:
            if retry.target not in self.announced_retries:
                target = "Mac" if retry.target == "mac" else retry.target
                text = (f"verify.sh: {target} attempt ended ({retry.reason}); "
                        f"waiting {retry.delay_seconds:g} s before each retry while natedev waits.")
                if placement_events:
                    self.on_event("retry " + text)
                else:
                    print(text, file=sys.stderr, flush=True)
                self.announced_retries.add(retry.target)

    def provider_diagnostics(self, diagnostics: tuple[placement.BusyProviderDiagnostic, ...]) -> None:
        from scripts.lib.user_zone import user_zone

        for diagnostic in diagnostics:
            if diagnostic not in self.last_provider_diagnostics:
                since = datetime.fromisoformat(diagnostic.since).astimezone(user_zone()).strftime("%H:%M")
                print(f"busy: {diagnostic.what} since {since}", file=sys.stderr)
                self.on_event("provider " + json.dumps({"target": diagnostic.target, "what": diagnostic.what}, separators=(",", ":")))
        self.last_provider_diagnostics = diagnostics

    def placement_notices(self, reply: wire.Assignment | wire.LocalPlacementGranted | wire.PlacementWait | wire.DispatchStatus,
                          *, placement_events: bool) -> None:
        from scripts.build_queue import placement

        if isinstance(reply, (wire.PlacementWait, wire.Assignment, wire.LocalPlacementGranted)):
            self.provider_diagnostics(reply.provider_diagnostics)
            # An empty list is sent too, so the step record drops an exclusion when the Mac gets room.
            if reply.mac_disk_exclusions != self.last_disk_exclusions:
                self.last_disk_exclusions = reply.mac_disk_exclusions
                self.on_event("disk " + ",".join(reply.mac_disk_exclusions))
        if isinstance(reply, wire.PlacementWait):
            self.retry_notices(reply.retry_notices, placement_events=placement_events)
            without_place = placement.FixedExclusion(placement.MAC_PERMISSION_WITHOUT_PLACE)
            self.permission_text = (without_place.reason if any(candidate.eligibility == without_place
                                                                for candidate in reply.eligibility) else "")
            # The spending check ends in seconds, so the line before it stays the reason.
            if not any(isinstance(candidate.eligibility, placement.TemporaryExclusion)
                       and candidate.eligibility.reason == placement.AWS_SPENDING_CHECK_WAIT
                       for candidate in reply.eligibility):
                excluded = placement.all_targets_excluded(reply.eligibility, name_full_cloud_slots=True)
                # The wait for one machine has its own line.
                named = isinstance(reply.wait, wire.PlacementResourceWait) and placement.machine_wait_text(
                    reply.wait.resource, reply.wait.reason)
                line = f"queue: {excluded.text()}" if excluded and not named else ""
                if line and line != self.exclusion_line:
                    self.status(line)
                    self.named_wait = ""
                self.exclusion_line = line
        elif (isinstance(reply, (wire.Assignment, wire.LocalPlacementGranted)) and reply.hana_image_stale
              and not self.announced_hana_image_stale):
            self.announced_hana_image_stale = True
            if first_hana_image_notice():
                print(placement.HANA_IMAGE_STALE, file=sys.stderr, flush=True)

    def resource_wait(self, reply: wire.PlacementResourceWait) -> None:
        from scripts.build_queue import placement
        from scripts.build_queue.admission_records import aws_gate_state_text

        previous = self.last_resource
        changed = not isinstance(previous, wire.PlacementResourceWait) or (
            previous.resource, previous.reason) != (reply.resource, reply.reason)
        if self.held and changed:
            if not isinstance(previous, wire.PlacementResourceWait):
                self.elapsed_memory_seconds += CLOCK.monotonic() - self.started
            self.on_event("done")
            self.held = False
        words = placement.machine_wait_text(reply.resource, reply.reason)
        named_wait = f"{reply.resource}: {words}" if words else ""
        named_before = bool(words) and named_wait == self.named_wait
        if not self.held or previous != reply or words and not named_before:
            holder = ({"kind": "session", "session_id": reply.holder.session_id, "session_name": ""}
                      if isinstance(reply.holder, placement.ResourceHolderSession) else
                      {"kind": "unit", "unit": reply.holder.unit}
                      if isinstance(reply.holder, placement.ResourceHolderUnit) else {"kind": "none"})
            self.on_event("resource " + json.dumps({"resource": reply.resource, "reason": reply.reason,
                "holder": holder}, separators=(",", ":")))
            aws = aws_gate_state_text(reply.aws_gate_refusal)
            aws_changed = isinstance(previous, wire.PlacementResourceWait) and previous.aws_gate_refusal != reply.aws_gate_refusal
            if not self.exclusion_line and not named_before and (self.place_text() or aws or aws_changed or words
                  or reply.reason in (placement.MAC_OUTAGE_WAIT, placement.HANA_GPU_RUN_LIMIT_WAIT)
                  or (reply.resource, reply.reason) == ("mac", "busy")):
                parts = (f"waiting for {reply.resource}: {words or reply.reason}", aws, self.place_text())
                self.status("; ".join(part for part in parts if part))
        self.held = True
        self.last_resource = reply
        self.named_wait = named_wait

    def status(self, text: str) -> None:
        """Print one wait status line; on a terminal, write it over the last status line."""
        stream = _status_stderr()
        if stream.isatty():
            print("\r\x1b[K" + text, end="", file=stream, flush=True)
            self.status_open = True
        else:
            print(text, file=stream, flush=True)

    def end_status(self) -> None:
        """End a status line that a terminal holds open, before other output."""
        if self.status_open:
            self.status_open = False
            print(file=_status_stderr(), flush=True)

    def __call__(self, reply: wire.Wait, *, since: float | None = None) -> None:
        from scripts.build_queue import admission_records as records
        from scripts.lib.user_zone import user_zone
        if isinstance(self.last_resource, wire.PlacementResourceWait):
            self.on_event("done")
            self.held = False
            self.last_resource = wire.PlacementEvidenceWait()
            self.named_wait = ""
            self.started = CLOCK.monotonic()
        first = not self.held
        if isinstance(reply.reason, wire.CloudSlotWait):
            reasons = (reply.text,)
            if first:
                self.held = True
                self.on_event("first")
                self.on_event('holder {"kind":"none"}')
            if first or reasons != self.last_reasons:
                self.status(reply.text)
                self.last_reasons = reasons
            return
        snapshot = reply.snapshot
        cause = snapshot.head_reason
        if isinstance(cause, records.HeadAdmissionStatus):
            cause = cause.cause
        order = snapshot.decision.order_hold
        if isinstance(cause, records.BehindHead) and isinstance(order, records.HeldBehindHead):
            blocker = order.waiter
            what = snapshot_codec.row_what(blocker.get("what", ""), blocker.get("step", ""))
            label = snapshot_codec.wait_line_name(blocker.get("unit", ""), blocker.get("session_name", ""),
                blocker.get("folder", ""), what, fallback_name=cause.head_name)
            # The service omits the free-memory phrase for a blocker in place one.
            phrase = snapshot.blocker_phrase or (records.LOCAL_MEMORY_WAIT if reply.text == "behind #1" else "")
            reasons = (records.blocking_waiter_text(label, phrase),)
        else:
            reasons = wait_reasons(snapshot)
        floor = ""
        if isinstance(cause, records.NeedsMemory) and cause.reserve > 0 and cause.free < cause.need + cause.reserve:
            floor = memory_safety_floor_text(cause.reserve)
            reasons = (floor,) if reply.position == 0 else (*reasons, floor)
        behind = isinstance(cause, records.BehindHead)
        if first:
            self.held = True
            self.on_event("first")
        if first or reply.snapshot.holder != self.last_holder:
            holder = reply.snapshot.holder
            payload = ({"kind": "session", "session_id": holder.session_id, "session_name": holder.session_name}
                       if isinstance(holder, records.SessionHolder) else
                       {"kind": "unit", "unit": holder.unit} if isinstance(holder, records.UnitHolder) else {"kind": "none"})
            self.on_event("holder " + json.dumps(payload, separators=(",", ":"), ensure_ascii=False))
            self.last_holder = reply.snapshot.holder
        aws = records.aws_gate_state_text(snapshot.aws_gate_refusal)
        reported_reasons = (*reasons, aws) if aws else reasons
        if not first and reported_reasons == self.last_reasons and reply.position == self.last_position:
            return
        self.last_reasons, self.last_position = reported_reasons, reply.position
        if first:
            arrival = CLOCK.now() if since is None else since
            prefix = (f"waiting for {records.wait_subject(snapshot)} since "
                      + datetime.fromtimestamp(arrival, user_zone()).strftime("%H:%M %Z"))
        else:
            prefix = f"still waiting for {records.wait_subject(snapshot)} ({int(CLOCK.monotonic() - self.started) // 60} min)"
        place = ("this build is the queue head" if reply.position == 1 else
                 f"place {reply.position} in line" if reply.position > 1 else "")
        subject = " ".join(name for value in (snapshot.repo, snapshot.step)
                           if (name := snapshot_codec.public_queue_text(value))) or "build"
        reason = ("reason: " + reasons[0] if behind else records.head_wait_text(snapshot.head_reason, user_zone())
            if isinstance(snapshot.head_reason, records.HeadAdmissionStatus) else
            records.pressure_text(snapshot.decision.pressure)
            if isinstance(snapshot.decision.pressure, records.MemoryPressure) else "reason: " + "; ".join(reasons))
        if floor and isinstance(snapshot.head_reason, records.HeadAdmissionStatus):
            reason += " · " + floor
        head = (f"head {snapshot_codec.select_queue_name(snapshot.head_label)} needs {snapshot.head_need / records.GIB:.1f} GiB"
                if not behind and snapshot.head_need and reply.position != 1 else "")
        parts = (place, f"{subject} needs {snapshot.peak.bytes / records.GIB:.1f} GiB",
                 f"{snapshot.available / records.GIB:.1f} GiB free", reason, head, aws,
                 self.place_text(),
                 "/build:page shows the detail" if first else "")
        self.status(f"{prefix}: " + "; ".join(part for part in parts if part))
        if first and not self.team_shown:
            self.team_shown = True
            if lines := self.team_hint():
                self.end_status()
                print("\n".join(lines), file=sys.stderr, flush=True)

    def elapsed_seconds(self, *, at: float | None = None) -> int:
        if isinstance(self.last_resource, wire.PlacementResourceWait):
            return int(self.elapsed_memory_seconds)
        if not (self.held or self.deadline_reached):
            return 0
        return int(self.elapsed_memory_seconds + (CLOCK.monotonic() if at is None else at) - self.started)

    def finished(self, *, left: bool = False, placement_events: bool = False) -> None:
        self.end_status()
        if not self.held:
            return
        if isinstance(self.last_resource, wire.PlacementResourceWait):
            if not (left and self.last_resource.resource == "natedev" and self.last_resource.reason == "blocked"):
                return
            text = "verify.sh: another machine is free; leaving natedev's hold wait to run there."
        else:
            seconds = self.elapsed_seconds()
            text = (f"another machine is free after {seconds // 60} min {seconds % 60} s: leaving the memory wait" if left else
                    f"memory free after {seconds // 60} min {seconds % 60} s: starting")
        if left and placement_events:
            self.on_event("left " + text)
        else:
            print(text, file=sys.stderr, flush=True)


def read_wait_notice(path: Path) -> PlacementWaitNotice | None:
    """The wait lines of the earlier checks of this placement; None when there are none."""
    if not path.exists():
        return None
    try:
        return wire.parse_record(path.read_text(), PlacementWaitNotice)
    except (ValueError, TypeError):
        path.unlink(missing_ok=True)
        return None


def resume_wait_output(output: WaitOutput, saved: PlacementWaitNotice) -> None:
    """Continue the wait lines of an earlier check, so a new check prints no second first line."""
    output.started, output.last_reasons = saved.started, saved.last_reasons
    output.last_position = saved.last_position
    output.elapsed_memory_seconds = saved.elapsed_memory_seconds
    output.last_provider_diagnostics = saved.provider_diagnostics
    output.exclusion_line, output.named_wait = saved.exclusion_line, saved.named_wait
    if isinstance(saved.last_reply, wire.Wait):
        output.last_holder = saved.last_reply.snapshot.holder
    else:
        output.last_resource = saved.last_reply
    output.held = not isinstance(saved.last_reply, wire.PlacementEvidenceWait)


def save_wait_notice(path: Path, output: WaitOutput,
                     last_wait: wire.Wait | wire.PlacementResourceWait | wire.PlacementEvidenceWait,
                     sampled_at: float, episode: str) -> None:
    notice = PlacementWaitNotice(output.started, output.last_reasons, output.last_position, last_wait,
                                 output.elapsed_memory_seconds, output.last_provider_diagnostics,
                                 sampled_at=sampled_at, episode=episode, exclusion_line=output.exclusion_line,
                                 named_wait=output.named_wait)
    write_text_atomic(path, wire.encode_record(notice), new_file_mode=0o600)


@dataclass(frozen=True)
class InferProfileAtUse:
    pass


INFER_PROFILE_AT_USE = InferProfileAtUse()


def step_identity(step: str, worktree: str) -> wire.Identity:
    from scripts.build_queue import admission_records as records

    return owned_identity(step, worktree, records.request_owner(worktree or os.getcwd()))


def owned_identity(step: str, worktree: str, owner: records.QueueCaller | records.OwnerNotGiven) -> wire.Identity:
    from scripts.build_queue import admission_records as records

    identity = records.waiter_identity(step, worktree, owner)
    return wire.Identity(identity["session_id"], identity["session_name"], identity["step"],
                         identity["folder"], identity.get("unit", ""))



OWNER_REFUSAL = ("build queue refused the step: it does not say who started it ({program}). "
                 "Set BUILDLOG_OWNER_STAFF_ID to the owner's staff id, or CLAUDE_SESSION_NAME to a name "
                 "when no staff member owns the work.")


def refuse_unowned(owner: records.QueueCaller | records.OwnerNotGiven) -> None:
    """Refuse a request that does not say who started it, before it enters the queue."""
    from scripts.build_queue import admission_records as records

    if isinstance(owner, records.OwnerNotGiven):
        raise CheckerFailure(OWNER_REFUSAL.format(program=owner.program))


def verify_call() -> records.VerifyStep:
    """Read the verify call facts from the shell that starts the step."""
    from scripts.build_queue import admission_records as records

    name = os.environ.get("BUILDLOG_VERIFY_VERB")
    call = os.environ.get("BUILDLOG_VERIFY_CALL", "")
    if name not in records.VERIFY_VERBS or not call:
        return records.NotVerifyCall()
    try:
        position = int(os.environ.get("BUILDLOG_VERIFY_POSITION", ""))
        total = int(os.environ.get("BUILDLOG_VERIFY_TOTAL", ""))
    except ValueError:
        return records.NotVerifyCall()
    if 1 <= position <= total:
        return records.VerifyCall(name, call, position, total)
    return records.NotVerifyCall()


STEP_PLAN_ENV = "BUILDLOG_STEP_PLAN"
STEP_PLAN: ContextVar[records.StepPlan] = ContextVar("step_plan")


def caller_step_plan() -> records.StepPlan | records.NoStepPlan:
    from scripts.build_queue.admission_records import NoStepPlan, StepPlan

    try:
        return STEP_PLAN.get()
    except LookupError:
        pass
    if value := os.environ.get(STEP_PLAN_ENV):
        number, _, count = value.partition("/")
        return StepPlan(int(number), int(count))
    return NoStepPlan()


@contextmanager
def declared_step(plan: records.StepPlan) -> Generator[None]:
    token = STEP_PLAN.set(plan)
    try:
        yield
    finally:
        STEP_PLAN.reset(token)


def end_step_plan(run: wire.RunIdentity) -> None:
    """Tell the service that the caller has no more steps."""
    try:
        _ = _query(wire.EndStepPlanRequest(run), wait_for_service=False)
    except (OSError, ValueError, conf.Unusable, wire.AdmissionUnavailable):
        # A service from before step plans has no planned hold.
        pass


def _request_item(item: records.ItemRecord | str | None = None) -> records.ItemRecord | None:
    if item is None:
        item = os.environ.get(ITEM_ENV)
        if not item:
            return None
        source = os.environ.get(ITEM_SOURCE_ENV, "SUBMITTED")
    elif isinstance(item, str):
        source = "SUBMITTED"
    else:
        if item.source == "MISSING":
            raise ValueError("Use --item L<number> to name the List item.")
        return item
    from scripts.build_queue.admission_records import ItemRecord

    return ItemRecord.from_source(item, source)


def step_request(argv: list[str], cwd: str, owner: wire.Owner, since: float, sidecar: str,
                 episode: str, profile: records.InferFromArgv | wire.Profile | InferProfileAtUse = INFER_PROFILE_AT_USE,
                 *, run: wire.RunIdentity | wire.NoRun = wire.NO_RUN, item: records.ItemRecord | str | None = None
                 ) -> wire.AdmitRequest:
    from scripts.build_queue import step_estimator, admission_records as records
    from scripts.buildlog import store

    recorded_item = _request_item(item)
    if isinstance(run, wire.NoRun):
        run = parse_run_identity(os.environ.get("BUILDLOG_RUN", ""))
    plan = caller_step_plan()
    if isinstance(run, wire.NoRun) and isinstance(plan, records.StepPlan) and sys.platform != "darwin":
        run = wire.RunIdentity(owner.pid, owner.start_time)
    if isinstance(profile, InferProfileAtUse):
        profile = records.INFER_FROM_ARGV
    config = records.read_memory_config(registry=records.StepRequestWithoutLocalLanes())
    estimate = step_estimator.step_estimate(argv, cwd, profile, lambda: datetime.fromtimestamp(CLOCK.now(), UTC),
                                  store.root(), config.policy, first_peak_bytes=config.program_first_peaks["cargo"],
                                  build_history_generation=lambda: build_history_generation(config))
    width_value = records.test_threads(argv)
    width_value = width_value or (int(os.environ["NEXTEST_TEST_THREADS"]) if os.environ.get("NEXTEST_TEST_THREADS", "").isdecimal() else None)
    width_value_typed: records.TestWidth = (records.RequestedTestWidth(width_value) if width_value else
        records.UnspecifiedTestWidth() if estimate.profile.step == "nextest" else records.NoTestWidth())
    call = os.environ.get("BUILDLOG_CALL_ID", "")
    caller = records.request_owner(estimate.profile.worktree or os.getcwd())
    refuse_unowned(caller)
    verify = verify_call()
    # A merge test marks each step that it queues: a verify step and a plain cargo step alike (List 2714).
    run_kind = (placement.merge_test_run(os.environ) if os.environ.get(placement.MERGE_TEST_RUN_ENV) == "1"
                else placement.STANDARD_RUN)
    identity = replace(owned_identity(estimate.profile.step, estimate.profile.worktree, caller),
                       verify=verify, item=recorded_item, run_kind=run_kind,
                       replaces=pending_replacement.runs_to_replace(run))
    if isinstance(estimate.profile, records.ProgramProfile):
        identity = replace(identity, folder=estimate.profile.worktree)
    return wire.AdmitRequest(episode, owner, tuple(argv), cwd, since, sidecar,
        identity,
        records.CallRecord(call) if call else records.NoCallRecord(), width_value_typed, estimate.profile,
        isinstance(estimate.cache, records.FreshTest), float(os.environ.get("BUILDLOG_MEM_TOKEN_BACK_AT", "0")), run,
        route=records.direct_cargo_route(), session=owning_session.owning_session(), plan=plan)


def write_shell_grant(path: Path, grant: wire.Admitted | wire.LaunchAdmitted, elapsed: int, unit: str = "") -> None:
    """Write assignments in the client process; the shell parses no protocol data.

    A unit name tells the shell to run the step as that transient unit, so the queue reads its status (List 2681).
    """
    values = {"BUILDLOG_MEM_OUTCOME": "Granted", "BUILDLOG_MEM_WAIT_S": str(elapsed), "BUILDLOG_STEP_UNIT": unit}
    if isinstance(grant, wire.Admitted):
        values.update(BUILDLOG_MEM_RESERVATION=grant.reservation, BUILDLOG_MEM_MAX_PATH=grant.max_path,
            BUILDLOG_MEM_WAVE_PATH=grant.wave_path, BUILDLOG_MEM_SAMPLING_CONTEXT=wire.encode_record(grant.sampling_context),
            BUILDLOG_MEM_CLEANUP_TIMING=wire.encode_record(grant.cleanup_timing))
    _ = path.write_text("".join(f"{key}={shlex.quote(value)}\n" for key, value in values.items()))


def write_local_shell_grant(path: Path, granted: wire.LocalPlacementGranted, command: Sequence[str],
                            elapsed: int) -> None:
    """Write the shell grant of a local placement; a lint command runs as its own transient unit (List 2681)."""
    # Inside the function, as before this function existed: only a local grant needs the unit name.
    from scripts.build_queue import step_unit

    unit = step_unit.unit_name(granted.assignment) if target_config.command_is_lint(command) else ""
    write_shell_grant(path, granted.grant, elapsed, unit)


# The Queue service down row on the Alerts page (scripts/alerts/registry.py).
DOWN_ALERT = 15


def down_alert() -> int:
    """Report a queue service outage to the duty holder, with a phone fallback."""
    from scripts.accounts import outage_alerts
    from scripts.alerts import switch
    from scripts.build_queue import admission_records as records
    from scripts.message import send_budget, send_result
    from scripts.message.session_send import session_send_argv
    from scripts.production import duty_alert, staff
    configuration = records.read_memory_config()
    started = CLOCK.monotonic()
    while True:
        try:
            _ = view()
            return 0
        except wire.AdmissionUnavailable:
            if CLOCK.monotonic() - started >= configuration.silence_seconds:
                break
            CLOCK.sleep(configuration.reconnect_seconds)
    if not switch.allowed(DOWN_ALERT):
        return 0
    settings = conf.read("lint")
    claimed = outage_alerts.claim("build-admission")
    if not isinstance(claimed, outage_alerts.AlertClaim):
        return 0

    def send(command: list[str], message: str = "") -> send_result.Outcome:
        try:
            result = subprocess.run(command, input=message, text=True, capture_output=True,
                                    timeout=send_budget.seconds(settings.number("sweep_sender_timeout_seconds")))
            header = send_result.parse_outcome(result.stdout)
            if isinstance(header, send_result.OutcomeHeader):
                print(f"{header.outcome.upper()}: {header.detail}", flush=True)
            outcome = send_result.send_outcome(result.returncode, result.stdout)
            if isinstance(outcome, send_result.ConfirmedSendOutcome):
                return outcome.header.outcome
            print(f"build admission: outage alert failed: {result.stderr.strip()}", file=sys.stderr)
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            print(f"build admission: outage alert failed: {error}", file=sys.stderr)
        return "failed"

    retained = False
    try:
        restart = "systemctl reset-failed build-admission.socket build-admission.service && systemctl start build-admission.socket build-admission.service"
        message = (f"The build queue service has not answered for {configuration.silence_seconds:g} seconds. Builds wait.\n"
                   "The service restarts by itself. Read journalctl -u build-admission.service.\n"
                   f"If the user must act, push the phone with this command: {restart}")
        try:
            recipient = duty_alert.recipient(staff.Duty.BUILD_QUEUE_ALERTS)
            session_outcome = send(session_send_argv(recipient.address, sender="build-admission", lint_settings=settings, urgent=False),
                                   recipient.message(message))
        except (OSError, ValueError) as error:
            print(f"build admission: outage alert failed: {error}", file=sys.stderr)
            session_outcome = "failed"
        release_outcomes = ("failed", "refused", "retry")
        retained = session_outcome not in release_outcomes
        if session_outcome not in ("sent", "kept"):
            from scripts.notify import push_texts
            command = push_texts.user_send_argv(push_texts.render("alert.blocked",
                sender="build-admission", title="Build queue service is down",
                action=f"On natedev, run: {restart}",
                body="The duty holder did not take the message. Builds wait until the service answers."))
            scripts = Path(__file__).resolve().parents[1]
            command.extend(["--clears-when", shlex.join([str(scripts / "lib/py"), str(Path(__file__).resolve()), "view"])])
            phone_outcome = send(command)
            retained = retained or phone_outcome not in release_outcomes
        return 0 if retained else 1
    finally:
        if retained:
            outage_alerts.delivered(claimed)
        else:
            outage_alerts.release(claimed)


def saved_cleanup_timing() -> wire.CleanupTiming:
    raw = os.environ.get("BUILDLOG_MEM_CLEANUP_TIMING")
    if raw:
        try:
            timing = wire.parse_record(raw, wire.CleanupTiming)
            if all(math.isfinite(value) and value > 0 for value in (timing.silence_seconds, timing.reconnect_seconds)):
                return timing
        except (ValueError, TypeError):
            pass
    return wire.PROTOCOL_CLEANUP_TIMING


class ClientArguments(argparse.Namespace):
    command: str = ""
    session_id: str = ""
    words: str | wire.WordsNotGiven = wire.WORDS_NOT_GIVEN
    reservation: str = ""
    value: int = 0
    member: str = ""
    machine: str = ""
    until: str = ""
    pid: int = 0
    since: float = 0.0
    sidecar: str = ""
    shell_state: Path | None = None
    wait_events: bool = False
    launch_only: bool = False
    argv: list[str] = []
    episode: str = ""
    attempt: str = ""
    repo_root: str = ""
    cargo_folder: Path | None = None
    package: str = ""
    kind: str = ""
    source_key: str = ""
    gpu_targets: bool = False
    region: str = ""
    run: str = ""
    replaces: list[RunNumber] = []
    item: str | None = None
    parent_episode: str = ""
    call_started: float = 0.0
    assignment_file: Path = Path()
    token: str = "none"
    writes_tree: bool = False
    memory_kill_retry: bool = False
    needs: list[target_config.StepFact] = []
    pinned_refusals: bool = False
    once: bool = False
    no_retry: bool = False
    outage_since: float | None = None
    outage_noticed: float | None = None
    reason: str = ""
    status: int = 0
    request_file: Path | None = None


def replacement_run(value: str) -> RunNumber:
    try:
        return typed_run_number(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"--replace {error}") from error


def step_facts(args: ClientArguments) -> tuple[wire.StepFactWord, ...]:
    """What the step needs, as the code of the step says: --needs, --writes-tree and --gpu-targets (List 2760).

    No caller names a machine (L2602 part a): --needs macos selects the Mac, and --needs linux-only any Linux machine.
    """
    facts: list[wire.StepFactWord] = [
        "macos" if need == target_config.StepFact.MACOS else "linux-only" for need in dict.fromkeys(args.needs)]
    if args.writes_tree:
        facts.append("tree-write")
    if args.gpu_targets:
        facts.append("gpu")
    return tuple(facts)


def _print_placement_refusal(reason: str) -> int:
    print("refused\t" + " ".join(reason.splitlines()))
    return 2


# The modules place-step loads after startup; the move lock covers their load, never a wait (List 617).
PLACEMENT_MODULES = (
    "scripts.aws_target.gate_pin", "scripts.build_hold.override_guard", "scripts.build_hold.owning_session",
    "scripts.build_queue.admission_protocol", "scripts.build_queue.admission_records", "scripts.build_queue.placement",
    "scripts.build_queue.step_estimator", "scripts.build_targets.build_targets", "scripts.buildlog.step_context",
    "scripts.buildlog.store", "scripts.lib.build_steps", "scripts.lib.limit_stops", "scripts.lib.ssh_command",
    "scripts.lint.tmp_sweep",
)


def _release_placement_startup_lock() -> None:
    """Load the place-step modules, then free the checkout move lock before the first service call."""
    global _startup_move_lock
    if _startup_move_lock is None:
        return
    for module in PLACEMENT_MODULES:
        _ = import_module(module)
    os.close(_startup_move_lock)
    _startup_move_lock = None


def _place_step(args: ClientArguments, output: WaitOutput) -> int:
    global _no_retry
    _release_placement_startup_lock()
    _no_retry = _NoRetry(args.outage_since, args.outage_noticed) if args.no_retry else None
    if args.command == "cancel-placement":
        from scripts.build_queue import placement, admission_records as records
        from scripts.buildlog import store

        start = records.process_start_time(args.pid)
        if start is None:
            raise CheckerFailure("owner no longer exists")
        owner = placement.SubmittingOwner(store.host_name(), args.pid, start)
        _ = cancel_placement(wire.CancelPlacement(uuid.uuid4().hex, args.episode, owner, args.reason))
        return 0
    placement_wait_state = args.assignment_file.with_name(args.assignment_file.name + ".wait")
    queued_episode_state = args.assignment_file.with_name(args.assignment_file.name + ".queued")
    already_queued = False
    keep_wait = False
    pinned_refusal_reported = False
    wait_result = os.environ.get("BUILDLOG_PLACEMENT_WAIT_RESULT", "") if args.wait_events else ""
    reported_elapsed = 0
    last_wait: wire.Wait | wire.PlacementResourceWait | wire.PlacementEvidenceWait | None = None
    finished_elapsed: int | None = None

    try:
        from scripts.build_queue import placement, admission_records as records
        from scripts.buildlog import store

        start = records.process_start_time(args.pid)
        if start is None:
            raise CheckerFailure("owner no longer exists")
        owner = placement.SubmittingOwner(store.host_name(), args.pid, start)
        from scripts.build_hold.owning_session import NoOwningSession, OwningSession

        step_argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
        placement_argv = tuple(step_argv)
        if placement_argv[:2] in (
            ("env", "HANA_GPU_TEST_MODE=only"), ("env", "HANA_GPU_TEST_MODE=none"),
        ):
            step_argv = step_argv[2:]
        episode = args.episode or f"{args.pid}-{start}-{args.source_key}"
        if (saved := read_wait_notice(placement_wait_state)) is not None:
            last_wait = saved.last_reply
            resume_wait_output(output, saved)
            if saved.sampled_at is not None:
                reported_elapsed = output.elapsed_seconds(at=saved.sampled_at)
                if saved.episode != episode:
                    # The lint judgment starts a new episode after formatting.
                    output.exclusion_line = ""
                    output.started += CLOCK.monotonic() - saved.sampled_at
        if queued_episode_state.exists():
            try:
                queued = wire.parse_record(queued_episode_state.read_text(), QueuedPlacementEpisode)
            except (ValueError, TypeError):
                queued_episode_state.unlink(missing_ok=True)
            else:
                already_queued = queued.episode == episode
        if args.assignment_file.exists():
            try:
                assigned = read_assignment(args.assignment_file)
            except (FileNotFoundError, ValueError, wire.AdmissionUnavailable):
                pass
            else:
                already_queued = already_queued or assigned.assignment.episode == episode
        def refresh_local() -> wire.AdmitRequest:
            return step_request(step_argv, os.getcwd(), wire.Owner(args.pid, start), args.since,
                                args.sidecar, episode, run=parse_run_identity(args.run), item=args.item)

        cargo_folder: placement.CargoFolder | placement.NoCargoFolder = placement.NoCargoFolder()
        if args.cargo_folder is not None:
            if not args.cargo_folder.is_absolute():
                raise CheckerFailure("the Cargo folder must be an absolute path")
            cargo_folder = placement.CargoFolder(args.cargo_folder.resolve())

        local = refresh_local()
        # Read the caller's own text before a placement replaces the assignment file.
        session = OwningSession(args.session_id) if args.session_id else NoOwningSession()
        mac_only = target_config.StepFact.MACOS in args.needs
        # A GPU-only test step keeps the configured GPU targets; the caller cannot name machines (List 2602).
        gpu_test_targets = target_config.gpu_test_targets(conf.read("build_targets")) if args.gpu_targets else ()
        registry = conf.read("build_targets") if mac_only else None
        identity = replace(local.identity, what=assignment_what(args.assignment_file), facts=step_facts(args),
                           replaces=(*local.identity.replaces, *args.replaces))
        # A Mac-only step is pinned to the configured macOS target, so the routing rule lets a build leave natedev.
        selection = (step_selection.Pinned(target_config.macos_target(registry)) if registry is not None
                     else step_selection.ROUTED)
        routing = target_config.ANY_ELIGIBLE_TARGET
        kind = args.kind or local.profile.step
        if kind == "nextest":
            kind = "test"
        elif kind in ("clippy", "mend-check"):
            kind = "lint"
        builder = placement_constraint_builder()
        constraints = builder(Path(args.repo_root or os.getcwd()), args.package,
            cast(placement.CommandKind, kind), placement_argv, session,
            execution_identity.SourceKeyKnown(args.source_key) if args.source_key else execution_identity.SourceKeyUnavailable("source key is unavailable"),
            routing, selection,
            writes_tree=args.writes_tree, gpu_test_targets=gpu_test_targets)
        if gpu_test_targets and not constraints.candidates:
            raise ValueError("No configured candidate matches gpu_test_targets")
        constraints = replace(constraints, cargo_folder=cargo_folder)
        if args.region:
            from scripts.aws_target.gate_pin import gate_pin

            constraints = replace(constraints, hana_gpu_region=gate_pin("", args.region).region)
        if mac_only and not args.writes_tree:
            constraints = replace(constraints, selection=placement.MacOnlyHost())
        prerequisite = (placement.TokenRequired(placement.TokenReadinessUnchecked())
                        if args.token in TOKEN_REQUIRED_CHOICES and args.once and not already_queued else
                        token_prerequisite(args.token) if args.token in TOKEN_REQUIRED_CHOICES else
                        placement.TokenHeld() if args.token == "held" else placement.TokenNotRequired())
        request = wire.PlacementRequest(episode, owner, args.since, local.profile, constraints,
            identity=identity, run=local.run, plan=local.plan if not args.parent_episode else records.NoStepPlan(),
            local=wire.LocalAdmissionContext(local.argv, local.cwd, local.sidecar, local.call,
                local.test_width, local.fresh_test, local.token_back_at,
                memory_kill_retry=args.memory_kill_retry), prerequisite=prerequisite,
            purpose=placement.SpeculativeCopy(args.parent_episode, args.call_started)
                if args.parent_episode else placement.NormalStep())
        if args.request_file is not None:
            write_text_atomic(args.request_file, wire.encode_request(request), new_file_mode=0o600)
            return 0
        report_refusal = not args.pinned_refusals
        with output.placement_wait():
            if already_queued:
                _ = report_prerequisite(wire.PrerequisiteReport(uuid.uuid4().hex, episode, owner, prerequisite),
                                        unit=identity.unit, report_refusal=report_refusal)
            while True:
                answer = request_placement(request, report_refusal=report_refusal)
                if isinstance(answer, wire.PlacementWait) and isinstance(answer.wait, wire.Wait):
                    output.placement_notices(answer, placement_events=args.wait_events)
                    _ = report_prerequisite(wire.PrerequisiteReport(uuid.uuid4().hex, episode, owner, prerequisite),
                                            unit=identity.unit, report_refusal=report_refusal)
                    answer = request_placement(request, report_refusal=report_refusal)
                if not isinstance(answer, wire.PlacementWait):
                    break
                output.placement_notices(answer, placement_events=args.wait_events)
                if _leave_queue():
                    _ = cancel_placement(wire.CancelPlacement(uuid.uuid4().hex, episode, owner,
                        "the caller left before placement"), unit=identity.unit)
                    finished_elapsed = output.elapsed_seconds()
                    raise _QueueLeft()
                # The first pass only lets a free remote target take the step; it is no memory wait.
                token_check = (isinstance(prerequisite, placement.TokenRequired)
                               and isinstance(prerequisite.readiness, placement.TokenReadinessUnchecked))
                if isinstance(answer.wait, wire.Wait) and not token_check:
                    output(answer.wait, since=answer.since)
                    last_wait = answer.wait
                elif isinstance(answer.wait, wire.PlacementResourceWait):
                    output.resource_wait(answer.wait)
                    last_wait = answer.wait
                elif isinstance(answer.wait, wire.PlacementEvidenceWait) and output.exclusion_line and last_wait is None:
                    last_wait = answer.wait
                sampled_at = CLOCK.monotonic()
                if last_wait is not None:
                    save_wait_notice(placement_wait_state, output, last_wait, sampled_at, episode)
                if isinstance(answer.wait, wire.Wait):
                    cause = answer.wait.reason
                    if isinstance(cause, records.HeadAdmissionStatus):
                        cause = cause.cause
                    if isinstance(cause, records.EstimateExpired):
                        local = cast(wire.AdmitRequest, _refreshed(local, refresh_local))
                        request = replace(request, profile=local.profile,
                            local=wire.LocalAdmissionContext(local.argv, local.cwd, local.sidecar, local.call,
                                local.test_width, local.fresh_test, local.token_back_at,
                                memory_kill_retry=args.memory_kill_retry))
                        continue
                    if args.once and isinstance(cause, records.PASSING_CAUSES):
                        # The episode line does not show the end of this cause, so the caller must ask again soon.
                        output.on_event("passing")
                if args.once:
                    if answer.eligibility:
                        write_text_atomic(queued_episode_state, wire.encode_record(QueuedPlacementEpisode(episode)),
                                          new_file_mode=0o600)
                    keep_wait = True
                    finished_elapsed = output.elapsed_seconds(at=sampled_at)
                    break
                CLOCK.sleep(records.read_memory_config().waiting_pass_seconds)
        if isinstance(answer, wire.PlacementWait):
            if not args.wait_events:
                print(wire.encode_reply(answer), end="")
            return 78
        output.placement_notices(answer, placement_events=args.wait_events)
        finished_elapsed = output.elapsed_seconds()
        if isinstance(answer, wire.DispatchStatus):
            reason = answer.state.reason if isinstance(answer.state, placement.ClosedAssignment) else answer.reason
            if args.pinned_refusals:
                pinned_refusal_reported = True
                return _print_placement_refusal(reason)
            if target_config.StepFact.MACOS in args.needs:
                print("refused\t" + reason)
            else:
                print(wire.encode_reply(answer), end="")
            return 2
        write_assignment(args.assignment_file, answer)
        if isinstance(answer, wire.LocalPlacementGranted) and args.shell_state is not None:
            write_local_shell_grant(args.shell_state, answer, placement_argv, finished_elapsed)
        if finished_elapsed and args.wait_events and not wait_result:
            output.on_event(f"memory-seconds {finished_elapsed}")
        output.finished(left=isinstance(answer, wire.Assignment), placement_events=args.wait_events)
        if output.held:
            output.on_event("done")
            output.held = False
        destination = answer.assignment.destination
        print("\t".join((destination.provider, destination.target, destination.host,
                         answer.assignment.episode, answer.assignment.attempt)))
        return 0
    except OutageHandOff as outage:
        # The episode stays queued; the shell calls again after the reconnect interval.
        keep_wait = True
        print(f"outage\t{outage.since:.6f}\t{outage.reconnect_seconds:g}\t{outage.noticed:.6f}")
        return PLACEMENT_OUTAGE_STATUS
    finally:
        if not keep_wait:
            if output.held:
                output.on_event("done")
                output.held = False
            if args.command == "place-step":
                try:
                    placement_wait_state.unlink(missing_ok=True)
                    queued_episode_state.unlink(missing_ok=True)
                except OSError as error:
                    if not pinned_refusal_reported:
                        raise
                    print(str(error), file=sys.stderr)
        if wait_result and finished_elapsed is not None and sys.exc_info()[0] in (None, _QueueLeft):
            try:
                atomic_sample(Path(wait_result), f"{max(0, finished_elapsed - reported_elapsed)}\n")
            except OSError as error:
                print(f"cannot record the placement wait: {error}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    for name in ("view", "explain", "down-alert", "code-version", "check-nested"):
        _ = subcommands.add_parser(name)
    end_plan_parser = subcommands.add_parser("end-step-plan")
    _ = end_plan_parser.add_argument("--run", default="")
    status_parser = subcommands.add_parser("placement-status")
    _ = status_parser.add_argument("--episode", required=True)
    _ = status_parser.add_argument("--attempt", required=True)
    _ = status_parser.add_argument("--launch-only", action="store_true")
    placement_parser = subcommands.add_parser("place-step")
    for name in ("episode", "repo-root", "package", "kind", "source-key", "session-id", "run", "sidecar", "parent-episode"):
        _ = placement_parser.add_argument("--" + name, default="")
    _ = placement_parser.add_argument("--replace", dest="replaces", action="append", type=replacement_run, default=[])
    _ = placement_parser.add_argument("--region", default="")
    _ = placement_parser.add_argument("--item", metavar="LNNNN")
    _ = placement_parser.add_argument("--gpu-targets", action="store_true")
    _ = placement_parser.add_argument("--cargo-folder", type=Path)
    _ = placement_parser.add_argument("--pid", type=int, default=os.getppid())
    _ = placement_parser.add_argument("--since", type=float, required=True)
    _ = placement_parser.add_argument("--call-started", type=float, default=0.0)
    _ = placement_parser.add_argument("--assignment-file", type=Path, required=True)
    _ = placement_parser.add_argument("--shell-state", type=Path)
    _ = placement_parser.add_argument("--request-file", type=Path)
    _ = placement_parser.add_argument("--token", choices=(*TOKEN_REQUIRED_CHOICES, "held", "none"), default="none")
    _ = placement_parser.add_argument("--writes-tree", action="store_true")
    _ = placement_parser.add_argument("--memory-kill-retry", action="store_true")
    # A step fact names what the step needs, not a machine; the queue derives the place (List 2602).
    _ = placement_parser.add_argument("--needs", action="append", type=target_config.StepFact,
                                      choices=tuple(target_config.StepFact), default=[])
    # mac_queue_run.py: the Mac queue route, pinned to the Mac target (List 845).
    _ = placement_parser.add_argument("--once", action="store_true")
    # List 2710: in an outage, exit with PLACEMENT_OUTAGE_STATUS and let the shell wait; --outage-since continues it.
    _ = placement_parser.add_argument("--no-retry", action="store_true")
    _ = placement_parser.add_argument("--outage-since", type=float)
    # The wall time of the last outage line, so a long outage still prints one at each outage_notice_seconds.
    _ = placement_parser.add_argument("--outage-noticed", type=float)
    _ = placement_parser.add_argument("--wait-events", action="store_true")
    _ = placement_parser.add_argument("--pinned-refusals", action="store_true")
    _ = placement_parser.add_argument("argv", nargs=argparse.REMAINDER)
    cancel_parser = subcommands.add_parser("cancel-placement")
    _ = cancel_parser.add_argument("--episode", required=True)
    _ = cancel_parser.add_argument("--pid", type=int, default=os.getppid())
    _ = cancel_parser.add_argument("--reason", default="caller cancelled")
    finish_parser = subcommands.add_parser("finish-step")
    _ = finish_parser.add_argument("--assignment-file", type=Path, required=True)
    _ = finish_parser.add_argument("--status", type=int, default=1)
    _ = finish_parser.add_argument("--reason", default="")
    _ = finish_parser.add_argument("--token", choices=TOKEN_REQUIRED_CHOICES, default="")
    pause_parser = subcommands.add_parser("release-step-memory")
    _ = pause_parser.add_argument("--assignment-file", type=Path, required=True)
    prerequisite_parser = subcommands.add_parser("report-prerequisite")
    _ = prerequisite_parser.add_argument("--assignment-file", type=Path, required=True)
    _ = prerequisite_parser.add_argument("--token", choices=TOKEN_REQUIRED_CHOICES, required=True)
    failed_parser = subcommands.add_parser("claim-failed")
    _ = failed_parser.add_argument("--assignment-file", type=Path, required=True)
    _ = failed_parser.add_argument("--reason", required=True)
    mine_parser = subcommands.add_parser("mine")
    _ = mine_parser.add_argument("session_id")
    for name in ("width", "token-wait"):
        mutation = subcommands.add_parser(name)
        _ = mutation.add_argument("reservation")
        if name != "token-wait":
            _ = mutation.add_argument("value", type=int)
    reload_parser = subcommands.add_parser("reload", help="reload the service in place (a producer or a showrunner)")
    _ = reload_parser.add_argument("--words", default=wire.WORDS_NOT_GIVEN, help="the user's words")
    allow_parser = subcommands.add_parser(
        "allow-machine", help="a producer pins the next run of one staff member to one machine (List 2602)")
    _ = allow_parser.add_argument("member", help="the staff member whose next run goes to the machine: a staff id, a current session id or one exact name")
    _ = allow_parser.add_argument("machine", help="the machine name")
    _ = allow_parser.add_argument("--until", required=True, help="HH:MM today or YYYY-MM-DD HH:MM in the user's zone; an unused permission ends then")
    _ = allow_parser.add_argument("words", help="the reason in words")
    _ = subcommands.add_parser(
        "machine-pin", help="print the machine a producer pinned this caller's run to, then the producer and reason")
    args = parser.parse_args(argv, namespace=ClientArguments())
    if args.command in ("check-nested", "place-step"):
        reason = nested_reservation_reason()
        if reason:
            if args.pinned_refusals:
                return _print_placement_refusal(reason)
            print(reason, file=sys.stderr)
            return 2
        if args.command == "check-nested":
            return 0
    if args.command == "code-version":
        print(LOADED_ADMISSION_CODE_VERSION)
        return 0
    if args.command == "end-step-plan":
        if isinstance(run := parse_run_identity(args.run), wire.RunIdentity):
            end_step_plan(run)
        return 0
    output = WaitOutput(on_event=(lambda event: print(event, flush=True))
                        if args.wait_events else lambda _event: None)
    retry_token = _ACQUISITION_RETRY.set(AcquisitionRetry(float("inf")))
    try:
        if args.command == "placement-status":
            if args.launch_only:
                return _print_placement_permission(args.episode, args.attempt)
            return _print_placement_status(args.episode, args.attempt)
        if args.command == "down-alert":
            return down_alert()
        if args.command == "finish-step":
            prerequisite = token_prerequisite(args.token) if args.token else KEEP_PLACEMENT_PREREQUISITE
            print(wire.encode_reply(finish_step(args.assignment_file, args.status, args.reason,
                prerequisite=prerequisite)), end="")
            return 0
        if args.command == "release-step-memory":
            assignment = read_assignment(args.assignment_file)
            if not isinstance(assignment, wire.LocalPlacementGranted):
                raise wire.AdmissionUnavailable("release-step-memory requires a local grant")
            answer = release(assignment.grant.reservation, 75, assignment.grant.cleanup_timing)
            if not isinstance(answer, wire.Ok):
                raise wire.AdmissionUnavailable("the service did not confirm the memory release")
            return 0
        if args.command == "report-prerequisite":
            reply = read_assignment(args.assignment_file)
            print(wire.encode_reply(report_prerequisite(wire.PrerequisiteReport(
                uuid.uuid4().hex, reply.assignment.episode, reply.assignment.owner, token_prerequisite(args.token)))), end="")
            return 0
        if args.command == "claim-failed":
            reply = read_assignment(args.assignment_file)
            print(wire.encode_reply(claim_failure(wire.ClaimFailure(
                uuid.uuid4().hex, reply.assignment, args.reason))), end="")
            return 0
        if args.command in ("place-step", "cancel-placement"):
            return _place_step(args, output)
        if args.command == "reload":
            return _print_reload(args.words)
        if args.command == "machine-pin":
            pin = machine_pin()
            if isinstance(pin, NoAnswer):
                raise wire.AdmissionUnavailable(pin.reason)
            if pin.machine:
                print(f"{pin.machine}\t{pin.producer}\t{pin.words}")
            return 0
        if args.command == "allow-machine":
            return _print_machine_permission(args.member, args.machine, args.until,
                                             "" if isinstance(args.words, wire.WordsNotGiven) else args.words)

        result = (view() if args.command == "view" else explain() if args.command == "explain" else
                  mine(args.session_id) if args.command == "mine" else width(args.reservation, args.value)
                  if args.command == "width" else token_wait(args.reservation, saved_cleanup_timing()))
        if isinstance(result, wire.Refused):
            return 2
        print(wire.encode_record(result))
    except _QueueLeft:
        output.finished(left=True)
        if args.shell_state is not None:
            _ = args.shell_state.write_text("BUILDLOG_MEM_OUTCOME=LeftQueue\nBUILDLOG_MEM_WAIT_S="
                + str(output.elapsed_seconds()) + "\n")
        return 75
    except (_QueueUnreachable, wire.AdmissionUnavailable, ValueError, OSError) as error:
        if isinstance(error, (RunReplaced, PlacementRefused)):
            reason = error.reason
            if isinstance(error, PlacementRefused) and not args.pinned_refusals:
                # The refusal handler already printed this line.
                if isinstance(error, NamedMachinesRefused) and target_config.StepFact.MACOS in args.needs:
                    # The caller must know a refusal of the Mac from a refusal of its replacement.
                    return _print_placement_refusal(reason)
                return 2
        elif isinstance(error, wire.AdmissionUnavailable):
            reason = f"admission service unavailable: {error.reason}"
            if args.command == "place-step" and not args.pinned_refusals:
                reason += "; step refused"
        elif isinstance(error, _QueueUnreachable):
            reason = str(error)
        else:
            reason = str(error) or "checker returned an error"
        if args.pinned_refusals:
            return _print_placement_refusal(reason)
        print(reason, file=sys.stderr)
        return 2
    finally:
        if output.held and args.command not in ("place-step", "cancel-placement"):
            output.on_event("done")
        _ACQUISITION_RETRY.reset(retry_token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
