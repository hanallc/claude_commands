"""The single admission loop owns reservations and durable queue state."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections import Counter, deque
from collections.abc import Collection, Generator, Iterable, Mapping, Sequence
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from contextvars import ContextVar, copy_context
import errno
import hashlib
import heapq
import json
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import UTC, datetime
from enum import Enum, auto
from functools import cache, cached_property, partial
from importlib import import_module
import math
import os
from pathlib import Path
from queue import SimpleQueue
import re
import select
import shlex
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
from types import MappingProxyType
from typing import TYPE_CHECKING, Callable, Protocol, cast, override

from scripts.mac_test import command_capture
from scripts.build_queue import admission_alerts
from scripts.build_queue import admission_state
from scripts.build_queue.admission_alerts import (
    ALERT_SEND, SourceLocation, source_alert_prefix, source_command_text, source_program,
    source_refusal_message,
)
from scripts.build_queue.admission_state import (
    AdmissionFit, CLOUD_SLOTS_FULL, CallerRelease, ClientReplayEntry, FirstStepHandOff,
    GUEST_CLEANUP_UNCONFIRMED, GUEST_SETTLEMENT_REQUESTED, LiveGrant, LocalGrantReturned, MacOutageFence,
    MacOffReading, NoMacOffReading, NoFinalizationIntent, NoLostLaunch, NoQueueUndoAnchor, NoVerifySlot, NotEnding,
    OwnerExited, PendingAdmission, PendingCloudGroup, PendingLeft, PendingVerifyGrants, QueueAnchor,
    QueueHeadAnchor, QueuePin, QueuePins, QueueRowAnchor, ReleaseStatus, RemoteVerifyLineage, ReplayEntry,
    ReservationEnding, ReservationRecord, ServiceState, SourceAlert, SourceAlertClear, TokenNotLeft,
    TokenWaiting, UsedVerifySlot, VerifyRunSlot, VerifySlotGrant, WaiterPlace, is_mac_linux_guest,
    parse_service_state,
)
from scripts.lint.memory_admit import numbered_waiting_view
from scripts.alerts import switch
from scripts.aws_target.daily_limit import COUNTED_IN_DAILY_LIMIT, DailyLimitScope, command_daily_limit
from scripts.aws_target.gate_pin import NO_PIN, UNPINNED, GatePin, PinValue, Pinned, command_pin
from scripts.build_queue import execution_identity
from scripts.build_hold.owning_session import NoOwningSession, OwningSession
from scripts.build_queue import snapshot_codec as codec
from scripts.build_queue import admission_wire as status_wire
from scripts.lib import cargo_target_config, conf, inotify, process_lineage
from scripts.lib.boot_identity import boot_identity
from scripts.lib.proc_text import read_proc_text
from scripts.lib.path_within import path_within
from scripts.lib.run_number import NoRunNumber, RunNumber, process_run_number
from scripts.lib.session_paths import sessions_directory
from scripts.lib.user_zone import user_zone
from scripts.build_queue import admission_code
from scripts.build_queue import admission_protocol as wire
from scripts.build_queue import admission_records as records
from scripts.build_queue import ci_job_start
from scripts.build_queue import named_machines
from scripts.build_queue.mac_install_hold import (
    MAC_BERTH_INSTALL_FAILED, MAC_BERTH_INSTALL_PENDING, MAC_BERTH_PENDING_FILE, MacInstallHold, read_mac_install_hold,
)
from scripts.build_queue import placement
from scripts.build_queue import stack_sampler
from scripts.build_queue import step_estimator
from scripts.build_queue import step_unit
from scripts.build_queue import progress_profile as progress
from scripts.build_queue import remote_use
from scripts.build_queue import memory_trace
from scripts.build_queue import cloud_progress
from scripts.build_queue import approved_moves, queue_snapshot
from scripts.build_targets import target_config
from scripts.build_targets.execution_transport import BoxTransport, ExecutionTransport, HanaGpuNextestTransport, is_box_target
from scripts.build_queue.admission_records import AdmissionWaitSnapshot, WaitHolder, reason_phrase
from scripts.build_queue.system_clock import SystemClock as SystemClock
from scripts.lint import memory_admit as gate
from scripts.message.address import SESSION_PREFIX, STAFF_PREFIX
from scripts.message.owner_role import OWNER_NOT_RECORDED
from scripts.build_hold import override_guard
from scripts.production import duty_alert, land_runs, staff

from scripts.buildlog import repository, store
from scripts.lib import test_phase
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, GateJobNotRecorded, StepJob
from scripts.build_queue.placement import MAC_LINUX_NO_ANSWER, MAC_LINUX_START_UNCONFIRMED
from scripts.lib.build_steps import (GATE_SCRIPTS, GATE_STEPS, MEMORY_CHART_STEPS, StepNames, command_program, gate_job_from_process,
                                     gate_trace_arguments, read_step_names)

from scripts.build_queue.scope_activity import (
    IdleService, LiveBuildRun, NoLiveBuildRun, NotServiceSlice, RunningServiceJob, WaitingServiceJob, UnmatchedServiceJob,
    ScopeActivityReader, ScopeProcesses,
)
from scripts.lint.build_shape import build_shape, recorded_build_shape
from scripts.lib.atomic_file import atomic_sample, write_text_atomic
from scripts.accounts import outage_alerts

if TYPE_CHECKING:
    from scripts.aws_target import gate_dispatch
    from scripts.build_targets.build_targets import MacDiskRecoveryRequest, MacDiskRecoveryState, RepositoryReaders
    from scripts.build_targets.mac_linux import EndProofSaved, GuestCleanupAlert, GuestSshIdentity, SavedGuestAttempt
    from scripts.mac_test import claim_state, eligibility, offload
    from scripts.mac_test.claim_state import ClaimScope, HeldClaim, RemoteJobClaim, StatePaths
    from scripts.production.gate_routes import SuiteMode




@dataclass
class ProviderConfiguration:
    """Reuse provider settings during one admission pass."""

    transports: dict[target_config.SshTarget, ExecutionTransport] = field(default_factory=dict)
    settings: dict[str | Path, conf.ConfigRead] = field(default_factory=dict)
    files: dict[Path, conf.ConfigurationBytes | OSError] = field(default_factory=dict)
    targets: dict[str, target_config.Target | records.UnregisteredTarget | conf.Unusable] = field(default_factory=dict)
    generations: dict[tuple[str, placement.ProviderSettings], str] = field(default_factory=dict)
    # The live fixed eligibility of each waiting request, read once per pass (List 2602).
    fixed_eligibility: dict[str, dict[str, placement.AllowedHost | placement.FixedExclusion]] = field(default_factory=dict)
    source_folders: dict[str, str] = field(default_factory=dict)
    mac_claims: dict[str, tuple[StatePaths, tuple[HeldClaim, ...]] | OSError | ValueError] = field(default_factory=dict)
    lost_mac_waits: dict[str, tuple[tuple[HeldClaim, str], ...]] = field(default_factory=dict)

    def lost_mac_claim_wait(self, destination: placement.PlacementDestination) -> str:
        """Name the lost claim that holds the Mac lane, or give no text. Read the reasons of a target once per pass."""
        from scripts.mac_test import claim_state, mac_test

        target = destination.target
        try:
            paths = claim_state.state_paths("" if target == "mac" else target)
            if target not in self.lost_mac_waits:
                self.lost_mac_waits[target] = mac_test.lost_claim_waits(paths)
        except (OSError, ValueError):
            self.lost_mac_waits[target] = ()
            return ""
        return mac_test.lost_claim_wait(paths, self.lost_mac_waits[target], destination.scope)

    def source_folder(self, folder: str) -> str:
        """Resolve each source folder once per pass."""
        if folder not in self.source_folders:
            try:
                self.source_folders[folder] = str(Path(folder).resolve())
            except (OSError, RuntimeError):
                self.source_folders[folder] = os.path.abspath(folder)
        return self.source_folders[folder]

    def current_mac_claims(self, target: str) -> tuple[StatePaths, tuple[HeldClaim, ...]]:
        """Read the claims of a Mac target once per pass, without the provider lock."""
        from scripts.mac_test import claim_state

        if target not in self.mac_claims:
            try:
                # The built-in Mac uses a fixed state directory even without an SSH registry entry.
                paths = claim_state.state_paths("" if target == "mac" else target)
                self.mac_claims[target] = paths, claim_state.read_claims(paths)
            except (OSError, ValueError) as error:
                self.mac_claims[target] = error
        claims = self.mac_claims[target]
        if isinstance(claims, (OSError, ValueError)):
            raise claims
        return claims

    @cached_property
    def aws_gate_paths(self) -> tuple[Path, Path, Path]:
        """Resolve the AWS state folder, the target registry and the account settings once per pass."""
        from scripts.aws_target.config import account_settings_path

        directory = target_config.ssh_target_state_directory("aws").resolve()
        return directory, conf.path("build_targets").resolve(), account_settings_path().resolve()

    def registered_target(self, name: str) -> target_config.Target | records.UnregisteredTarget:
        if name not in self.targets:
            try:
                self.targets[name] = records.effective_target(name, placement.ConfiguredProviderSettings(),
                    configuration=self.read("build_targets"))
            except conf.Unusable as error:
                self.targets[name] = error
        target = self.targets[name]
        if isinstance(target, conf.Unusable):
            raise target
        return target

    def target(self, name: str, settings: placement.ProviderSettings
               ) -> target_config.Target | records.UnregisteredTarget:
        target = self.registered_target(name)
        return records.ssh_target_settings(target, settings) if isinstance(target, target_config.SshTarget) else target

    def transport(self, target: target_config.SshTarget) -> ExecutionTransport:
        if target not in self.transports:
            self.transports[target] = target_config.read_execution_transport(target, configuration=self.read(target.settings))
        return self.transports[target]

    def read(self, file: str | Path) -> conf.ConfigRead:
        if file not in self.settings:
            self.settings[file] = conf.read(file, load=self.snapshot)
        return self.settings[file]

    def snapshot(self, path: Path) -> conf.ConfigurationBytes:
        if path not in self.files:
            try:
                self.files[path] = conf.read_bytes(path)
            except OSError as error:
                self.files[path] = error
        contents = self.files[path]
        if isinstance(contents, OSError):
            raise contents
        return contents

    def contents(self, path: Path) -> bytes:
        return self.snapshot(path).data

    @cached_property
    def scaler_lanes_open(self) -> dict[str, bool]:
        """Read each scaler's effective lane state once per pass."""
        lanes: dict[str, bool] = {}
        registry = self.read("build_targets")
        try:
            targets = target_config.read_registered_targets(purpose=target_config.RegistryRead.PLACEMENT,
                                                            configuration=registry)
        except conf.Unusable:
            return lanes
        for target in targets:
            if isinstance(target, target_config.ScalerTarget):
                try:
                    limit = target_config.enabled_lane_limit(registry, target.name, "claude_commands", required=True)
                    lanes[target.name] = not isinstance(limit, target_config.ClosedLane)
                except conf.Unusable:
                    continue
        return lanes

    def generation(self, name: str, settings: placement.ProviderSettings) -> str:
        key = name, settings
        if key not in self.generations:
            try:
                target = self.registered_target(name)
            except conf.Unusable:
                # The probe reports the registry error for this target.
                target = records.UnregisteredTarget()
            targets = (target,) if isinstance(target, target_config.SshTarget) else ()
            self.generations[key] = status_wire.placement_configuration_digest(name, settings,
                targets=targets, read_bytes=self.contents)
        return self.generations[key]


_PASS_PROVIDER_CONFIGURATION: ContextVar[ProviderConfiguration] = ContextVar("pass_provider_configuration")


def _provider_configuration() -> ProviderConfiguration:
    current = _PASS_PROVIDER_CONFIGURATION.get(None)
    return ProviderConfiguration() if current is None else current


def _aws_call_limit() -> float:
    """Return the time limit in seconds for one AWS call."""
    with conf.report_key_changes():
        return _provider_configuration().read("cloud_gate").number("api_timeout_s")


class CloudGateProvider(Protocol):
    def availability(self, *, mode: SuiteMode, daily_limit: DailyLimitScope, pin: GatePin
                     ) -> placement.Available | placement.Unavailable | placement.EvidenceNeeded: ...

    def reconcile_dispatch(self, binding: gate_dispatch.GateDispatchBinding) -> None: ...


def scaler_provider() -> CloudGateProvider:
    """Load the scaler adapter on the provider evidence worker."""
    return cast(CloudGateProvider, cast(object, import_module("scripts.aws_target.cloud_gate_run")))


# The scaler gives no answer yet when a cost file changes during its spending check.
type ScalerEligibility = placement.AllowedHost | placement.TemporaryExclusion | placement.EvidenceNeeded


def scaler_availability(mode: SuiteMode, daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT,
                        pin: GatePin = NO_PIN) -> ScalerEligibility:
    try:
        result = scaler_provider().availability(mode=mode, daily_limit=daily_limit, pin=pin)
    except AttributeError:
        return placement.TemporaryExclusion("AWS availability is unavailable")
    if isinstance(result, placement.Available):
        return placement.AllowedHost()
    # A cost file that changed during the spending check gives no answer yet.
    return result if isinstance(result, placement.EvidenceNeeded) else placement.TemporaryExclusion(result.reason)


class ScalerReader(Protocol):
    def read(self, mode: SuiteMode, daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT,
             pin: GatePin = NO_PIN) -> ScalerEligibility: ...

    def spending(self, bindings: tuple[gate_dispatch.GateDispatchBinding, ...], now: int, wake: Callable[[], None],
                 daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT,
                 run: placement.SpendingRun = placement.SpendingRun.GATE) -> Future[ScalerEligibility]: ...

    def close(self) -> None: ...


class InProcessScalerReader:
    """Read AWS availability and check AWS spending on the calling thread."""

    def read(self, mode: SuiteMode, daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT,
             pin: GatePin = NO_PIN) -> ScalerEligibility:
        from scripts.build_queue.scaler_reading import start_limit_notice_delivery

        answer = scaler_availability(mode, daily_limit, pin)
        start_limit_notice_delivery(answer, time.time())
        return answer

    def spending(self, bindings: tuple[gate_dispatch.GateDispatchBinding, ...], now: int, wake: Callable[[], None],
                 daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT,
                 run: placement.SpendingRun = placement.SpendingRun.GATE) -> Future[ScalerEligibility]:
        """Give the answer at once, so the pass that asks uses it and no wake is necessary."""
        from scripts.build_queue.scaler_reading import aws_gate_spending, start_limit_notice_delivery

        _ = wake

        answer: Future[ScalerEligibility] = Future()
        started = time.monotonic()
        eligibility = aws_gate_spending(bindings, now, daily_limit=daily_limit, run=run)
        start_limit_notice_delivery(eligibility, now + (time.monotonic() - started))
        answer.set_result(eligibility)
        return answer

    def close(self) -> None:
        pass


@dataclass(frozen=True)
class SpendingAnswer:
    """One AWS spending check for the AWS grants that the service held when the check started."""
    bindings: tuple[gate_dispatch.GateDispatchBinding, ...]
    started_at: float
    eligibility: Future[ScalerEligibility]


@dataclass(frozen=True)
class ScalerReading:
    """One AWS availability reading that every scaler key of the same target and gate mode shares."""
    started_at: float
    finished_at: float
    eligibility: ScalerEligibility


class GuestSettlementProvider(Protocol):
    def settlement(self, episode: str, attempt: int, *,
                   legacy_holder_ended: bool = False) -> placement.Settled | placement.Pending: ...

    def guest_cleanup_notice(self, episode: str, attempt: int) -> EndProofSaved | GuestCleanupAlert: ...


def mac_linux_provider() -> GuestSettlementProvider:
    """Load the guest settlement provider on the evidence worker."""
    return cast(GuestSettlementProvider, cast(object, import_module("scripts.build_targets.mac_linux")))


def guest_settlement(episode: str, attempt: int, *, holds_slot: Callable[[], bool],
                     reconcile_started: Callable[[], None] = lambda: None,
                     legacy_holder_ended: bool = False) -> placement.DispatchPathState:
    try:
        provider = mac_linux_provider()
        result = provider.settlement(episode, attempt, legacy_holder_ended=legacy_holder_ended)
    except AttributeError:
        return placement.DispatchPathPending("Mac Linux settlement is unavailable")
    if isinstance(result, placement.Pending):
        reconcile = cast(Callable[[str, int], bool | None] | None, getattr(provider, "reconcile_unproven", None))
        if reconcile is not None and holds_slot() and reconcile(episode, attempt) is True:
            reconcile_started()
    return placement.DispatchPathSettled() if isinstance(result, placement.Settled) else placement.DispatchPathPending(result.reason)


@dataclass(frozen=True)
class GuestNoStartSettled(placement.DispatchPathSettled):
    """The journal proves that this guest claim never started."""


def _guest_claim_rows(claim: placement.ProviderClaimReference) -> Generator[dict[str, object]]:
    """Read complete journal rows for this attempt and claim."""
    attempt = execution_identity.attempt_key(claim.episode, claim.attempt)
    try:
        with target_config.mac_linux_end_proof_journal().open("rb") as journal:
            for line in journal:
                if not line.endswith(b"\n"):
                    continue
                try:
                    value = cast(object, json.loads(line))
                    if not isinstance(value, dict):
                        continue
                    row = cast(dict[str, object], value)
                    written_at = row.get("written_at")
                    if (row.get("attempt") != attempt or row.get("claim") != claim.claim_id
                            or not isinstance(row.get("detail"), str)
                            or not isinstance(written_at, (int, float)) or isinstance(written_at, bool)
                            or not math.isfinite(written_at)):
                        continue
                except (ValueError, OverflowError, RecursionError):
                    continue
                yield row
    except FileNotFoundError:
        return


def _guest_no_start_proven(claim: placement.ProviderClaimReference) -> bool:
    """Distinguish no start from a finished run in the guest settlement journal."""
    no_start = False
    for row in _guest_claim_rows(claim):
        if row.get("result") == "proven":
            return False
        if row.get("result") == "not started":
            no_start = True
    return no_start


@dataclass(frozen=True)
class GuestProbeRoute:
    ssh_hops: tuple[str, str]
    guest_user: str


def _guest_launch_route(claim: placement.ProviderClaimReference) -> GuestProbeRoute | None:
    """Read the route if the launch records agree."""
    routes: set[GuestProbeRoute] = set()
    for row in _guest_claim_rows(claim):
        if row.get("result") != "awaiting arm":
            continue
        mac, guest, user = row.get("mac_host"), row.get("guest_host"), row.get("guest_user")
        if not (isinstance(mac, str) and mac and isinstance(guest, str) and guest and isinstance(user, str) and user):
            return None
        routes.add(GuestProbeRoute((mac, guest), user))
    return routes.pop() if len(routes) == 1 else None


@dataclass(frozen=True)
class GuestDispatchPending(placement.DispatchPathPending):
    """The launch journal identifies the route for this pending dispatch."""

    route: GuestProbeRoute


CARGO_CAPTURE_ROOT = Path("/tmp/cargo-tile")
READING_ALERT_KEY = "build-admission-reading"
# One row for each Mac grant: asked at, given at, destination and run (List 465).
MAC_GRANTS_FILE = "mac_grants.jsonl"

PlacementEvidenceKeys = dict[tuple[str, placement.PlacementDestination], placement.HostEvidenceKey | placement.EvidenceNeeded]


class ScalerSwitchedOff(ValueError):
    """The scaler switch or lane closed after placement."""


@dataclass(frozen=True)
class RetryAfterAvailability:
    """The target needs an available reading taken after the decline."""
    declined_at: float
    reason: str


def confirms_guest_run(assignment: placement.PlacementAssignment,
                       evidence: execution_identity.ExecutionEvidence) -> bool:
    """Use execution evidence that matches the assigned guest and attempt."""
    destination = assignment.destination
    if (not is_mac_linux_guest(destination) or not assignment.attempt
            or not isinstance(evidence, execution_identity.ObservedExecution)):
        return False
    identity = evidence.identity
    return (identity.host == destination.host and identity.pid > 0 and bool(identity.start_time)
            if isinstance(identity, execution_identity.ProcessExecution)
            else (identity.target, identity.attempt) == (destination.target, assignment.attempt))


@dataclass(frozen=True)
class MacLinuxReadyForProbe:
    """The guest is enabled and its backoff permits a reading."""

    registry: conf.ConfigRead
    target: target_config.SshTarget
    failed_at: float


def mac_linux_backoff(now: float, *, key: placement.HostEvidenceKey | None = None
                      ) -> MacLinuxReadyForProbe | placement.TemporaryExclusion:
    from scripts.mac_test import eligibility

    try:
        configuration = _provider_configuration()
        registry = configuration.read("build_targets")
        if key is None:
            registered = target_config.read_targets(purpose=target_config.RegistryRead.PLACEMENT, configuration=registry)
            guests = tuple(target for target in registered if target_config.is_gate_guest(target))
            target = guests[0] if len(guests) == 1 else None
        else:
            target = configuration.target(key.destination.target, key.settings)
        if not isinstance(target, target_config.SshTarget):
            return placement.TemporaryExclusion("mac_linux_unregistered")
        if target.platform != "linux":
            return placement.TemporaryExclusion("mac_linux_settings_unreadable")
        if isinstance(target_config.enabled_lane_limit(registry, target.name, "claude_commands"),
                      target_config.ClosedLane):
            return placement.TemporaryExclusion("mac_linux_off")
    except (OSError, ValueError):
        return placement.TemporaryExclusion("mac_linux_settings_unreadable")
    # The SSH adapter keeps guest backoff in its original state directory.
    state_target = eligibility.MAC_LINUX_TARGET
    try:
        backoff = eligibility.read_backoff(now, state_target, strict=True)
        if isinstance(backoff, eligibility.ActiveBackoff):
            return placement.TemporaryExclusion("mac_linux_backoff")
        if isinstance(backoff, eligibility.UnreadableBackoff):
            return placement.TemporaryExclusion("mac_linux_backoff_unreadable")
        failed_at = eligibility.backoff_path(state_target).stat().st_mtime
    except target_config.ConfigError:
        return placement.TemporaryExclusion("mac_linux_unregistered")
    except FileNotFoundError:
        failed_at = float("-inf")
    except OSError:
        return placement.TemporaryExclusion("mac_linux_backoff_unreadable")
    return MacLinuxReadyForProbe(registry, target, failed_at)


@dataclass(frozen=True)
class NoReadingHold:
    """No unreadable reading currently holds a queued start."""


@dataclass(frozen=True)
class UnreadableReadingHold:
    since: float
    path: Path
    reason: str


@dataclass(frozen=True)
class NoReadingAlertDelivery:
    """No reading alert sender has started."""


@dataclass(frozen=True)
class ReadingAlertDelivery:
    thread: threading.Thread


@dataclass
class SourceAlertJob:
    entry: SourceAlert | SourceAlertClear
    future: Future[bool] | None = None

    @property
    def delivered(self) -> bool:
        return (self.future is not None and self.future.done()
                and self.future.exception() is None and self.future.result())

    @property
    def failed(self) -> bool:
        return self.future is not None and self.future.done() and not self.delivered


class AdmissionAlertSend:
    """Track the bounded sender without waiting for the ledger update."""

    def __init__(self, launch_gate: command_capture.CaptureLaunchGate, *, urgent: bool = False) -> None:
        self.launch_gate: command_capture.CaptureLaunchGate = launch_gate
        self.active: threading.Lock = threading.Lock()
        self.urgent: bool = urgent

    def send(self, recipient: str, message: str, once_key: str = "") -> bool:
        token = ALERT_SEND.set(self)
        try:
            if self.urgent:
                return admission_alerts.send_admission_alert(recipient, message, once_key=once_key, urgent=True)
            # A plain alert keeps the calls that the alert tests patch.
            if once_key:
                return admission_alerts.send_admission_alert(recipient, message, once_key=once_key)
            return admission_alerts.send_admission_alert(recipient, message)
        finally:
            ALERT_SEND.reset(token)

    def send_build_queue_alert(self, message: str, once_key: str = "") -> bool:
        try:
            recipient = duty_alert.recipient(staff.Duty.BUILD_QUEUE_ALERTS)
        except (OSError, ValueError) as error:
            print(f"memory admission: cannot route the build queue alert: {error}", file=sys.stderr)
            return False
        return self.send(recipient.address, recipient.message(message), once_key=once_key)

    def finish(self) -> None:
        """Wait for a sender that has started."""
        with self.active:
            pass


# The Queue reading, Placement recovery and Source refusal rows on the Alerts page (scripts/alerts/registry.py).
READING_ALERT = 55
PLACEMENT_ALERT = 58
# The Head with no client row on the Alerts page: the owner hears once that its run's queue client stopped (List 1188).
NO_CLIENT_ALERT = 67
MAC_RETURN_ALERT = 76
MAC_RETURN_TITLE = "Mac available with build queue turned off"
# A live placement client asks again when its episode line or a hold changes, and at the latest after half of the
# estimate refresh time. A client silent for two estimate refresh times has stopped (List 1188).
# The factor is a rule of this code, not a value to tune.
NO_CLIENT_REFRESH_TIMES = 2


def run_owner_address(session: str) -> str:
    """Address the session that started a run.

    A staff member gets its staff address, so send.py takes the route of its family. A Codex worker's thread id is
    not a Claude conversation, and a session address takes the Claude route. A session with no staff row keeps
    the session address."""
    members = records.queue_staff()
    member = members.by_member_reference(session) if isinstance(members, staff.StaffSnapshot) else None
    return f"{STAFF_PREFIX}{member.id}" if member is not None else f"{SESSION_PREFIX}{session}"


def reading_alert_recipient() -> duty_alert.Recipient:
    """The staff row that holds the build reading alert duty (List 303, List 2578)."""
    return duty_alert.recipient(staff.Duty.BUILD_READING_ALERTS)


def deliver_reading_alert(sender: AdmissionAlertSend, claimed: outage_alerts.AlertClaim,
                          hold: UnreadableReadingHold, elapsed: float) -> None:
    """Send the claimed alert outside the admission pass. A switched-off alert counts as delivered."""
    if not switch.allowed(READING_ALERT):
        outage_alerts.delivered(claimed)
        return
    message = (f"Build admission: {hold.path} is unreadable.\nReason: {hold.reason}\n"
               f"This reading has held build starts for {elapsed:g} seconds.\n"
               "Restore the reading on natedev. Admission holds starts until the reading works.")
    delivered = False
    try:
        target = reading_alert_recipient()
        if sender.send(target.address, target.message(message)):
            outage_alerts.delivered(claimed)
            delivered = True
    except (OSError, ValueError, subprocess.TimeoutExpired, conf.Unusable, staff.StaffUnreadable) as error:
        print(f"memory admission: reading alert failed: {error}", file=sys.stderr)
    finally:
        if not delivered:
            outage_alerts.release(claimed)


class AdmissionAlertSender:
    """Run ledger operations in submission order outside the admission loop."""

    def __init__(self) -> None:
        self.pending: SimpleQueue[Callable[[], None] | None] = SimpleQueue()
        self.thread: threading.Thread | None = None
        self.closed: threading.Event = threading.Event()
        self.wake_lock: threading.Lock = threading.Lock()

    def submit[T](self, action: Callable[[], T]) -> Future[T]:
        result: Future[T] = Future()

        def complete() -> None:
            try:
                result.set_result(action())
            except Exception as error:
                result.set_exception(error)
                print(f"memory admission: alert operation failed: {error}", file=sys.stderr)

        if self.thread is None:
            self.thread = threading.Thread(target=self._send, name="admission-alerts", daemon=True)
            self.thread.start()
        self.pending.put(complete)
        return result

    def _send(self) -> None:
        while (action := self.pending.get()) is not None and not self.closed.is_set():
            action()

    def wake(self, descriptor: int) -> None:
        with self.wake_lock:
            if not self.closed.is_set():
                try:
                    os.eventfd_write(descriptor, 1)
                except BlockingIOError:
                    pass

    def close(self) -> None:
        with self.wake_lock:
            self.closed.set()
        self.pending.put(None)


def clear_source_refusal(prefix: str, observed_at: float) -> bool:
    try:
        _ = outage_alerts.clear_prefix(prefix, observed_at, delivered_only=True)
        return True
    except (OSError, ValueError) as error:
        print(f"memory admission: cannot clear source refusal alert: {error}", file=sys.stderr)
        return False


def source_location(request: wire.AdmitRequest | wire.LaunchRequest | wire.PlacementRequest) -> SourceLocation:
    profile = request.profile
    identity = profile.repository
    repo = (identity.name or profile.repo or identity.key
            if isinstance(identity, records.RepositoryIdentity) else profile.repo)
    if isinstance(request, wire.PlacementRequest):
        repo = repo or request.constraints.repository
    return SourceLocation(repo, source_folder(request))


def source_folder(request: wire.AdmitRequest | wire.LaunchRequest | wire.PlacementRequest) -> str:
    folder = request.identity.folder or request.profile.worktree
    if isinstance(request, wire.AdmitRequest):
        folder = request.cwd or folder
    elif isinstance(request, wire.PlacementRequest) and isinstance(request.local, wire.LocalAdmissionContext):
        folder = request.local.cwd or folder
    return resolved_source_folder(folder) if folder else ""


def resolved_source_folder(folder: str) -> str:
    return _provider_configuration().source_folder(folder)


def source_process_text(proc: Path, pid: int) -> str:
    """Show the process ID and program reported by procfs."""
    try:
        program = source_program(read_proc_text(proc / str(pid) / "cmdline").partition("\0")[0])
    except OSError:
        program = "unavailable"
    return f"{pid} {program}"


@contextmanager
def retry_cleanup(path: Path) -> Generator[None]:
    """Keep failed cleanup records for the next pass."""
    try:
        yield
    except (OSError, ValueError, TypeError, KeyError) as error:
        print(f"memory admission: cannot finish cleanup {path}: {error}; will retry", file=sys.stderr)


def _live_run(run: wire.RunIdentity) -> LiveBuildRun:
    return LiveBuildRun(run.pid, run.start_time, 0.0)


class Clock(Protocol):
    def now(self) -> float: ...
    def monotonic(self) -> float: ...


class Readings(Protocol):
    def host(self) -> records.HostMemory | records.ReadingUnavailable: ...
    def pressure(self, host: records.HostMemory, policy: records.AdmissionPolicy) -> records.Pressure: ...
    def build_space(self, floor: int) -> records.BuildSpaceHold | records.NoBuildSpaceHold: ...
    def compilers(self) -> list[records.StepMemory]: ...
    def reservation(self, path: Path, row: records.Reservation, now: datetime,
                    processes: dict[int, gate.ProcessIdentity], proc: Path, policy: records.AdmissionPolicy) -> records.StepMemory: ...


class SystemReadings:
    def __init__(self) -> None:
        self.swap_in: gate.SwapInHistory = gate.SwapInHistory()

    def host(self) -> records.HostMemory | records.ReadingUnavailable:
        try:
            host = gate.read_meminfo(Path(os.environ.get("BUILDLOG_MEMINFO", "/proc/meminfo")))
            window = conf.read("build_admission").whole("agent_swap_window_seconds")
            returning = self.swap_in.read(Path(os.environ.get("BUILDLOG_VMSTAT", "/proc/vmstat")), time.monotonic(), window)
            return (replace(host, swap_in_window_bytes=returning, swap_in_window_seconds=window)
                    if isinstance(returning, int) else returning)
        except (OSError, ValueError, conf.Unusable) as error:
            return records.ReadingUnavailable(str(error) or "memory reading unavailable")

    def pressure(self, host: records.HostMemory, policy: records.AdmissionPolicy) -> records.Pressure:
        return gate.read_pressure(host, policy=policy)

    def build_space(self, floor: int) -> records.BuildSpaceHold | records.NoBuildSpaceHold:
        from scripts.lib.build_folders import build_root

        try:
            root = build_root(settings=conf.read("build_folders"))
            reading = os.statvfs(root)
        except (OSError, conf.Unusable) as error:
            hold = records.BuildSpaceUnreadable(str(error))
            print(f"memory admission: {records.build_space_text(hold)}", file=sys.stderr)
            return hold
        free = reading.f_bavail * reading.f_frsize // records.GIB
        return records.BuildSpaceLow(free, floor) if free < floor else records.NoBuildSpaceHold()

    def compilers(self) -> list[records.StepMemory]:
        return gate.sccache_memory()

    def reservation(self, path: Path, row: records.Reservation, now: datetime,
                    processes: dict[int, gate.ProcessIdentity], proc: Path, policy: records.AdmissionPolicy) -> records.StepMemory:
        return gate.reservation_memory(path, row, now, processes, proc, policy)


@dataclass(frozen=True)
class LiveOwnerIdentity:
    start_time: str


@dataclass(frozen=True)
class OwnerProcessGone:
    pass


@dataclass(frozen=True)
class OwnerProcessUnreadable:
    reason: str


OwnerStartReading = LiveOwnerIdentity | OwnerProcessGone | OwnerProcessUnreadable
OwnerProcessReading = gate.ProcessIdentity | OwnerProcessGone | OwnerProcessUnreadable


def linux_owner_process(pid: int, proc: Path) -> OwnerProcessReading:
    """Read the parent PID and start time from one process record."""
    if pid <= 0:
        return OwnerProcessUnreadable("invalid process id")
    try:
        stat = read_proc_text(proc / str(pid) / "stat")
    except (FileNotFoundError, ProcessLookupError):
        return OwnerProcessGone()
    except OSError as error:
        return OwnerProcessUnreadable(str(error))
    _, separator, rest = stat.rpartition(")")
    fields = rest.split()
    if (not separator or len(fields) <= 19 or not fields[19].isascii() or not fields[19].isdigit()
            or fields[0] not in ("R", "S", "D", "Z", "T", "t", "X", "x", "K", "W", "P", "I")):
        return OwnerProcessUnreadable("invalid process stat fields")
    if fields[0] in ("Z", "X"):
        return OwnerProcessGone()
    try:
        return gate.ProcessIdentity(int(fields[1]), fields[19])
    except ValueError:
        return OwnerProcessUnreadable("invalid parent process id")


def owner_may_be_live(reading: OwnerStartReading, start_time: str) -> bool:
    """Keep a known owner until a reading confirms that it ended."""
    return isinstance(reading, OwnerProcessUnreadable) or reading == LiveOwnerIdentity(start_time)


class Proc(Protocol):
    @property
    def path(self) -> Path: ...
    def processes(self) -> dict[int, gate.ProcessIdentity]: ...
    def owner_start(self, pid: int) -> OwnerStartReading: ...
    def owner_process(self, pid: int) -> OwnerProcessReading: ...
    def pidfd(self, pid: int) -> int: ...
    def lifetime(self, row: records.Reservation, owner_live: bool
                 ) -> gate.StepLifetime: ...


class SystemProc:
    @property
    def path(self) -> Path:
        return Path(os.environ.get("BUILDLOG_PROC", "/proc"))

    def processes(self) -> dict[int, gate.ProcessIdentity]:
        return gate.process_table(self.path)

    def owner_start(self, pid: int) -> OwnerStartReading:
        if sys.platform == "darwin":
            from scripts.lib import process_start

            reading = process_start.process_start(pid)
            if isinstance(reading, process_start.Started):
                return LiveOwnerIdentity(reading.start)
            if isinstance(reading, process_start.Unreadable):
                return OwnerProcessUnreadable(reading.reason)
            return OwnerProcessGone()
        process = self.owner_process(pid)
        return LiveOwnerIdentity(process.start) if isinstance(process, gate.ProcessIdentity) else process

    def owner_process(self, pid: int) -> OwnerProcessReading:
        root = self.path
        if "BUILDLOG_PROC" not in os.environ and (verify_root := os.environ.get("VERIFY_PROC_ROOT")) is not None:
            root = Path(verify_root)
        return linux_owner_process(pid, root)

    def pidfd(self, pid: int) -> int:
        return os.pidfd_open(pid)

    def lifetime(self, row: records.Reservation, owner_live: bool
                 ) -> gate.StepLifetime:
        return gate.reservation_lifetime(row, owner_live)


def matches_build_estimate(repo: str, repo_identity: str, shape: str,
                           profile: records.StepProfile, estimate_shape: str) -> bool:
    return (step_estimator.history_matches_repository({"repo": repo, "repo_identity": repo_identity}, profile.repository)
            and (not shape or not estimate_shape
                 or recorded_build_shape(shape) == recorded_build_shape(estimate_shape)))


def waiter_place(row: records.Waiter, episode: str, *, run: wire.RunIdentity | wire.NoRun = wire.NO_RUN
                 ) -> WaiterPlace:
    """Keep a logical identity with every active place."""
    return WaiterPlace(wire.Owner(row["pid"], row["start_time"]), row["since"], episode,
        row.get("token_left_at", TokenNotLeft()),
        queue_identity=gate.queue_life_identity(row), move_id=row.get("move_id", ""),
        ci_runner=row.get("ci_runner", ""), run=run, ci_job_start=records.waiter_job_start(row),
        github_run=records.waiter_github_run(row), item=row.get("item"), run_kind=row.get("run_kind", placement.STANDARD_RUN))




def admitted_gate_job(request: wire.AdmitRequest, proc: Path, *,
                      keep_landing_label: bool = True) -> StepJob | GateJobNotRecorded:
    """Keep the request's gate job or read the local caller's command."""
    recorded = request.identity.job
    if isinstance(recorded, StepJob) and (keep_landing_label or recorded.step != "pre-merge-test"):
        return recorded
    step = request.profile.step
    if step in ("gate", "test-affected"):
        job = gate_job_from_process(step, proc / str(request.owner.pid), start_time=request.owner.start_time)
        if isinstance(job, StepJob):
            return job
    return GATE_JOB_NOT_RECORDED


def record_ordinary_job(row: records.Waiter, request: wire.AdmitRequest | wire.LaunchRequest, proc: Path) -> None:
    """Record the job without a landing label from the request."""
    recorded = request.identity.job
    if isinstance(recorded, StepJob) and recorded.step == "pre-merge-test":
        _ = row.pop("what", None)
    job = admitted_gate_job(request, proc, keep_landing_label=False) if isinstance(request, wire.AdmitRequest) else recorded
    if isinstance(job, StepJob) and job.step != "pre-merge-test":
        row["job"] = job
    else:
        _ = row.pop("job", None)


@dataclass(frozen=True)
class LandingTest:
    """The gate descends from a live land of the merge unit."""

    land: wire.Owner


@dataclass(frozen=True)
class OrdinaryTest:
    """The request has no verified landing mark."""


ORDINARY_TEST = OrdinaryTest()


def landing_test(request: wire.AdmitRequest | wire.LaunchRequest, proc: Path,
                 connection: Connection | NoConnection, *, placed: bool = False) -> LandingTest | OrdinaryTest:
    """Check the local gate's owner and find the land in its socket peer's lineage."""
    if (not isinstance(request, wire.AdmitRequest) or request.profile.step != "gate"
            or isinstance(connection, NoConnection) and not placed):
        return OrdinaryTest()
    pid = connection.credentials.pid if isinstance(connection, Connection) else request.owner.pid
    lineage = process_lineage.read_caller_lineage(proc, pid, process_lineage.process_start_time(pid, proc))
    owner = process_lineage.ProcessIdentity(request.owner.pid, request.owner.start_time)
    if not isinstance(lineage, process_lineage.ConfirmedCallerLineage) or owner not in lineage.processes:
        return OrdinaryTest()
    job = admitted_gate_job(request, proc)
    if not isinstance(job, StepJob) or job.step not in ("test-all", "test-modules", "pre-merge-test"):
        return OrdinaryTest()
    land = land_runs.merge_land(proc, lineage.processes - {owner})
    if isinstance(land, land_runs.NoMergeLand):
        return OrdinaryTest()
    return LandingTest(wire.Owner(land.pid, land.start_time))


def step_staff(row: records.Waiter, host: str) -> staff.StaffId | records.NoEndedStepStaff:
    """Resolve the fixed staff ID while the caller's step is live."""
    try:
        members = staff.local_snapshot()
    except staff.StaffUnreadable:
        return records.NoEndedStepStaff()
    reference = row.get("session_id", "")
    member = members.by_member_reference(reference) if reference else None
    folder = Path(row.get("folder", ""))
    if member is None and folder.is_absolute():
        member = members.unit_by_worktree(host, folder) or members.by_worktree(host, folder)
    return member.id if member is not None else records.NoEndedStepStaff()


def reservation_row(record: ReservationRecord) -> records.Reservation:
    """Project service state into the shared reservation record."""
    row: records.Reservation = {
        "pid": record.owner.pid, "start_time": record.owner.start_time, "need": record.need,
        "repo": record.repo, "step": record.step, "worktree": record.worktree,
        "admitted_at": record.admitted_at, "sidecar": record.sidecar,
        "test_threads": record.test_width, "call_id": record.call,
        "reservation_id": record.reservation_id, "queue_waiter": record.queue_waiter,
        "scoped": bool(record.sidecar) and isinstance(record.place, wire.LocalPlace), "test_scope": record.test_scope,
        "package": record.package, "filters": list(record.filters),
    }
    if isinstance(record.run, wire.RunIdentity):
        row["build_run"] = _live_run(record.run)
        row["run_origin"] = records.CallerRun(row["build_run"])
        row["slot_staff"] = record.slot_staff
    if isinstance(record.gate_job, StepJob):
        row["job"] = record.gate_job
    if "item" in record.queue_waiter:
        row["item"] = record.queue_waiter["item"]
    if isinstance(record.plan, records.StepPlan):
        row["step_plan"] = record.plan
    if record.plan_ended:
        row["step_plan_ended"] = True
    if isinstance(record.verify_slot, VerifySlotGrant):
        row["uses_verify_slot"] = True
    if record.repo_identity:
        row["repo_identity"] = record.repo_identity
    if record.shape:
        row["shape"] = record.shape
    if record.cargo_profile:
        row["cargo_profile"] = record.cargo_profile
    if not isinstance(record.test_phase_need, gate.NoTestPhaseNeed) or record.test_phase_need.reason != "not_recorded":
        row["test_phase_need"] = gate.test_phase_need_record(record.test_phase_need)
    if not isinstance(record.finalization, NoFinalizationIntent):
        row["finalization"] = record.finalization
    if not isinstance(record.charge_use, test_phase.NoTestPhaseChargeUse):
        row["test_phase_charge_use"] = record.charge_use
    return row


@cache
def gate_worktree_repository_name(worktree: str) -> str | records.UnknownRepository:
    """Read the Git repository name for this gate worktree."""
    try:
        key = repository.repository_key(worktree)
        if key == store.UNKNOWN_IDENTITY or key.startswith(repository.MANIFEST_IDENTITY_PREFIX):
            return records.UnknownRepository()
        if key.startswith("git-root:"):
            return repository.repo_name(worktree) or records.UnknownRepository()
        return key.rsplit("/", 1)[-1] or records.UnknownRepository()
    except (OSError, ValueError):
        return records.UnknownRepository()


def gate_repository_name(step: str, repository_name: str, worktree: str) -> str:
    """Resolve the Git repository for a gate with a legacy program profile."""
    if step in records.REPOSITORY_GATE_STEPS and Path(repository_name).is_absolute() and Path(worktree).is_absolute():
        name = gate_worktree_repository_name(resolved_source_folder(worktree))
        if isinstance(name, str):
            return name
    return repository_name


def gate_trace_shape(host: str, repo: str, step: str, job: StepJob | GateJobNotRecorded,
                     argv: tuple[str, ...], command: tuple[str, ...]) -> memory_trace.GeneralTraceShape:
    if isinstance(job, StepJob):
        step = job.step
        argv = gate_trace_arguments(job, command)
    return memory_trace.GeneralTraceShape(host, repo, step, argv)


def profile_repository_name(profile: records.StepProfile | records.ProgramProfile) -> str:
    """Get the repository name used by the run limits."""
    if isinstance(profile.repository, records.RepositoryIdentity):
        identity = profile.repository
        if identity.key.startswith(repository.MANIFEST_IDENTITY_PREFIX):
            return ""
        if Path(identity.key).is_absolute():
            named = gate_worktree_repository_name(identity.key)
            if isinstance(named, str):
                return target_config.lane_repository_name(named)
        return target_config.lane_repository_name(identity.name or profile.repo)
    if isinstance(profile, records.ProgramProfile):
        return gate_repository_name(profile.step, profile.repo, profile.worktree)
    return profile.repo


def legacy_source_alert_clear(key: str, entry: ReplayEntry) -> SourceAlertClear | None:
    if (type(entry) is ReplayEntry and isinstance(entry.reply, wire.Ok)
            and isinstance(entry.ended_at, (int, float)) and not entry.reservation
            and isinstance(entry.undo_anchor, NoQueueUndoAnchor)
            and re.fullmatch(r"source-refused:[0-9a-f]{64}:", key)):
        return SourceAlertClear(key, float(entry.ended_at))
    return None


class ReplayLedger(dict[str, ReplayEntry]):
    """Index live replies and expiry without scanning ended replies each pass."""

    def __init__(self, entries: dict[str, ReplayEntry]) -> None:
        super().__init__()
        self.revision: int = 0
        self.live: set[str] = set()
        self.ended: list[tuple[float, int, str]] = []
        for key, entry in entries.items():
            self[key] = entry

    @override
    def __setitem__(self, key: str, entry: ReplayEntry) -> None:
        if self.get(key) is entry:
            return
        if legacy_source_alert_clear(key, entry) is not None:
            entry = ClientReplayEntry(entry.reply, entry.ended_at, entry.reservation, entry.undo_anchor)
        super().__setitem__(key, entry)
        self.revision += 1
        if isinstance(entry.ended_at, LiveGrant):
            self.live.add(key)
        else:
            self.live.discard(key)
            heapq.heappush(self.ended, (entry.ended_at, self.revision, key))

    @override
    def __delitem__(self, key: str) -> None:
        super().__delitem__(key)
        self.live.discard(key)
        self.revision += 1

    def expire(self, cutoff: float, protected_keys: set[str], reservations: set[str]) -> None:
        retained: list[tuple[float, int, str]] = []
        while self.ended and self.ended[0][0] <= cutoff:
            at, revision, key = heapq.heappop(self.ended)
            entry = self.get(key)
            if entry is None or entry.ended_at != at:
                continue
            if key in protected_keys or entry.reservation in reservations:
                retained.append((at, revision, key))
            else:
                del self[key]
        for item in retained:
            heapq.heappush(self.ended, item)


CLOUD_REQUEST_ROW = "cloud-request:"
CLOUD_GROUP_ROW = "cloud-group:"


def _cloud_wait_id(episode: str, place: wire.CloudPlace) -> str:
    if isinstance(place.group, status_wire.CloudGroup):
        return CLOUD_GROUP_ROW + place.group.key
    return CLOUD_REQUEST_ROW + episode


@dataclass(frozen=True)
class QueueMoveRevision:
    line: records.QueueMoveLine
    pins: QueuePins = ()
    full_order: tuple[str, ...] = ()
    first_place: int = 0


def queue_anchor_at(order: Sequence[str], index: int) -> QueueAnchor:
    return QueueRowAnchor(order[index - 1]) if index else QueueHeadAnchor()


def numbered_kept(held: tuple[records.HeldPlace, ...], line: records.QueueMoveLine | records.QueueMoveUnavailable
                  ) -> tuple[records.HeldPlace, ...]:
    """Number each kept place by its place in the move line, the same numbers the waiting rows use."""
    if not isinstance(line, records.QueueMoveLine):
        return held
    positions = {member.row_id: index for index, member in enumerate(line.order(), 1)}
    numbered = [replace(place, position=positions[records.kept_id(place)]) for place in held
                if records.kept_id(place) in positions]
    return tuple(sorted(numbered, key=lambda place: place.position))


def pinned_order(order: list[str], pins: QueuePins) -> list[str]:
    """Follow the pinned rows after each row in the main order."""
    if not pins:
        return order
    members = set(order)
    followers = {pin.anchor: pin.row_id for pin in pins if pin.row_id in members
                 and (isinstance(pin.anchor, QueueHeadAnchor) or pin.anchor.row_id in members)}
    pinned = set(followers.values())
    ordered: list[str] = []
    seen: set[str] = set()
    roots = (QueueHeadAnchor(), *(QueueRowAnchor(row_id) for row_id in order if row_id not in pinned))
    # Visit rows left in a cycle in their original order.
    for anchor in (*roots, *(QueueRowAnchor(row_id) for row_id in order)):
        while True:
            if isinstance(anchor, QueueRowAnchor):
                if anchor.row_id in seen:
                    break
                seen.add(anchor.row_id)
                ordered.append(anchor.row_id)
            if anchor not in followers:
                break
            anchor = QueueRowAnchor(followers.pop(anchor))
    return ordered


def move_queue_pin(full_order: tuple[str, ...], queue_pins: QueuePins, row_id: str,
                   destination: wire.QueueDrop | QueueAnchor, first_place: int = 0
                   ) -> tuple[tuple[str, ...], QueuePins]:
    order = list(full_order)
    members = set(order)
    other_pins = tuple(pin for pin in queue_pins if pin.row_id not in members)
    pins = {pin.row_id: pin.anchor for pin in queue_pins if pin.row_id in members
            and (isinstance(pin.anchor, QueueHeadAnchor) or pin.anchor.row_id in members)}
    old_index = order.index(row_id)
    old_anchor = queue_anchor_at(order, old_index)
    moved = QueueRowAnchor(row_id)
    del order[old_index]
    if old_index < len(order) and pins.get(order[old_index]) == moved:
        pins[order[old_index]] = old_anchor

    if isinstance(destination, QueueHeadAnchor):
        index = 0
    elif isinstance(destination, QueueRowAnchor):
        index = order.index(destination.row_id) + 1
    else:
        index = order.index(destination.neighbor) + int(destination.side == "after")
    index = min(max(index, first_place), len(order))
    anchor = queue_anchor_at(order, index)
    if index < len(order) and pins.get(order[index]) == anchor:
        pins[order[index]] = moved
    pins[row_id] = anchor
    order.insert(index, row_id)
    return tuple(order), (*other_pins, *(QueuePin(member, pins[member]) for member in order if member in pins))


def preview_queue_move(revision: QueueMoveRevision, row_id: str,
                       destination: wire.QueueDrop | QueueAnchor) -> QueueMoveRevision | None:
    members = {member.row_id: member for member in revision.line.order()}
    moving = members.get(row_id)
    if moving is None or not moving.movable:
        return None
    if isinstance(destination, wire.QueueDrop):
        group = set(revision.full_order)
        visible_order = [member for member in members if member in group]
        old_index = visible_order.index(row_id)
        del visible_order[old_index]
        if destination.neighbor not in visible_order:
            return None
        index = visible_order.index(destination.neighbor) + int(destination.side == "after")
        if index == old_index:
            return revision
        if index == 0:
            destination = QueueHeadAnchor()
    order, pins = move_queue_pin(revision.full_order, revision.pins, row_id, destination, revision.first_place)
    return replace(revision, line=reordered_move_line(revision.line, order), full_order=order, pins=pins)


def reordered_move_line(line: records.QueueMoveLine, order: Sequence[str]) -> records.QueueMoveLine:
    """Put the waiting members and the kept places of the line in the given queue order (List 835)."""
    by_id = {member.row_id: member for member in line.order()}
    kept_runs = dict(zip((member.row_id for member in line.kept), line.kept_runs, strict=True))
    members: list[records.QueueMoveMember] = []
    kept: list[records.QueueMoveMember] = []
    for row_id in order:
        if row_id in kept_runs:
            kept.append(by_id[row_id])
        elif row_id in by_id:
            members.append(replace(by_id[row_id], kept_before=len(kept)))
    return replace(line, members=tuple(members), kept=tuple(kept),
                   kept_runs=tuple(kept_runs[member.row_id] for member in kept))


def follows_run_limit(limits: records.RepositoryRunLimits, machine: str, row: records.Waiter) -> bool:
    """The step counts in the run limit of its repository on this machine."""
    return "verify" in row or isinstance(limits.for_step(
        machine, row.get("repository_name", ""), row.get("step", ""), ci_job=bool(row.get("ci_runner"))),
        records.RepositoryRunLimit)


def reservation_uses_verify_slot(record: ReservationRecord, slot: VerifyRunSlot) -> bool:
    if isinstance(record.verify_slot, VerifySlotGrant):
        return record.verify_slot.key == slot.key
    if isinstance(record.verify_slot, NoVerifySlot):
        return False
    # An old grant can outlive the process that linked it to the slot owner.
    return (isinstance(record.place, wire.LocalPlace) and "verify" in record.queue_waiter
            and record.queue_waiter.get("repository_name", record.repo) == slot.repository)


def saved_verify_run_slots(state: ServiceState) -> dict[str, VerifyRunSlot]:
    """Keep legacy slots only when the state records a local grant."""
    slots = {key: slot for key, slot in state.verify_run_slots.items() if key == slot.key}
    if len(slots) == len(state.verify_run_slots):
        return slots
    granted: set[VerifyRunSlot] = set()
    for record in state.reservations.values():
        if isinstance(record.place, wire.LocalPlace) and "verify" in record.queue_waiter:
            repository = record.queue_waiter.get("repository_name", record.repo)
            granted.add(VerifyRunSlot(repository, record.owner))
            if isinstance(record.run, wire.RunIdentity):
                granted.add(VerifyRunSlot(repository, wire.Owner(record.run.pid, record.run.start_time)))
    for saved in state.assignments.values():
        assignment = saved.assignment
        request = state.placement_requests.get(assignment.episode)
        if (assignment.destination.provider == "local" and isinstance(saved.permission, placement.PermissionConsumed)
                and request is not None and isinstance(request.identity.verify, records.VerifyCall)):
            repository = profile_repository_name(request.profile)
            granted.add(VerifyRunSlot(repository, wire.Owner(request.owner.pid, request.owner.start_time)))
            if isinstance(request.run, wire.RunIdentity):
                granted.add(VerifyRunSlot(repository, wire.Owner(request.run.pid, request.run.start_time)))
    slots.update((slot.key, slot) for slot in state.verify_run_slots.values() if slot in granted)
    return slots


@dataclass(frozen=True)
class SystemReadingPlan:
    """The reader owns these records until it publishes the next reading."""
    config: records.MemoryConfig
    reservations: tuple[ReservationRecord, ...]
    runs: tuple[wire.RunPlace, ...]
    waiting: bool


@dataclass(frozen=True)
class MissingSample:
    """The sampler has not written this file."""


@dataclass(frozen=True)
class UnreadableSample:
    """The sampler file could not be read."""


@dataclass(frozen=True)
class SampleFile:
    text: str | MissingSample | UnreadableSample
    modified_at: float | records.PeakTimeUnknown


def sample_file(path: Path) -> SampleFile:
    try:
        text: str | MissingSample | UnreadableSample = path.read_text()
    except FileNotFoundError:
        text = MissingSample()
    except (OSError, UnicodeError):
        text = UnreadableSample()
    try:
        modified: float | records.PeakTimeUnknown = path.stat().st_mtime
    except OSError:
        modified = records.PeakTimeUnknown()
    return SampleFile(text, modified)


@dataclass(frozen=True)
class ReservationEvidence:
    """Physical memory and sampler observations without a policy charge."""
    memory: records.StepMemory
    peak: SampleFile
    wave: SampleFile
    phase: test_phase.ObservedTestPhase | test_phase.UnobservedTestPhase
    scope: str


def raw_reservation_memory(record: ReservationRecord, row: records.Reservation,
                           lifetime: gate.StepLifetime, processes: dict[int, gate.ProcessIdentity],
                           proc: Path) -> records.StepMemory:
    _ = record
    if isinstance(lifetime, gate.EndedStep):
        return records.GoneMemory()
    if isinstance(lifetime, gate.PopulatedStepScope):
        try:
            return gate.scope_memory(lifetime.directory, gate.ScopeMembershipPass())
        except FileNotFoundError:
            identity = processes.get(row["pid"])
            if identity is None or identity.start != row["start_time"]:
                return records.GoneMemory()
    return gate.tree_memory(row["pid"], row["start_time"], processes, proc)


def reservation_charge(evidence: ReservationEvidence, row: records.Reservation,
                       now: float, policy: records.AdmissionPolicy) -> records.StepMemory:
    """Apply the current reservation and policy to unchanged physical evidence."""
    memory = gate.step_promise(row, evidence.memory)
    phase = gate.test_phase_history(row, memory, evidence.phase)
    if isinstance(memory, records.MeasuredMemory) and isinstance(phase, records.TestPhaseStarted):
        return replace(memory, peak_history=phase)
    try:
        if isinstance(evidence.peak.text, UnreadableSample):
            raise ValueError("unreadable peak")
        peak = 0 if isinstance(evidence.peak.text, MissingSample) else int(evidence.peak.text)
        if peak < 0:
            raise ValueError("negative peak")
    except ValueError:
        return (replace(memory, unknown_peak_promise=row["need"], peak_history=records.PeakFileUnreadable(row["need"]))
                if isinstance(memory, records.MeasuredMemory) else memory)
    last_near_peak = now
    peak_at = evidence.peak.modified_at if peak > 0 else records.PeakTimeUnknown()
    peak_time: float | records.PeakTimeUnknown = records.PeakTimeUnknown()
    old_sampler = False
    if isinstance(evidence.wave.text, MissingSample) and peak > 0:
        old_sampler = True
        if isinstance(peak_at, float):
            last_near_peak = peak_at
            peak_time = peak_at
    elif isinstance(evidence.wave.text, str):
        try:
            sampled, recorded = map(int, evidence.wave.text.split())
            if sampled == peak and recorded >= 0:
                last_near_peak = recorded
                peak_time = recorded
        except ValueError:
            pass
    history: records.PeakHistory = (records.PeakSoFar(peak, peak_at, peak_time, old_sampler)
                                if peak > 0 else records.NoPeakRecorded())
    hold = policy.peak_hold.seconds_for(row.get("step", ""))
    if not gate.release_build(row) and now - last_near_peak >= hold:
        history = records.PeakDecayed(0, peak, last_near_peak, last_near_peak + hold, old_sampler)
        peak = 0
    if isinstance(memory, records.MeasuredMemory):
        return replace(memory, observed_peak=peak, peak_history=history)
    if isinstance(memory, records.PromisedMemory):
        return records.PromisedMemory(max(memory.bytes, peak))
    return memory


@dataclass(frozen=True)
class SystemEvidence:
    read_at: float
    started_monotonic: float
    processes: Mapping[int, gate.ProcessIdentity]
    lifetimes: Mapping[str, gate.StepLifetime]
    reservations: Mapping[str, ReservationEvidence]
    # The reader thread is done with this reader when it publishes the reading; only the pass uses it after that.
    activity: ScopeActivityReader = field(compare=False)
    unowned: tuple[records.UnownedSliceMemory, ...]
    scope_members: Mapping[str, frozenset[int]]
    scope_process_memory: Mapping[int, records.MeasuredMemory]
    scope_workers: Mapping[str, frozenset[int]]
    between: tuple[records.RunningStep, ...]
    host: records.HostMemory | records.ReadingUnavailable
    pressure: records.Pressure
    compilers: tuple[records.StepMemory, ...]
    reading_identity: object = field(default_factory=object, init=False, compare=False, repr=False)

    def build_run(self, pid: int) -> LiveBuildRun | NoLiveBuildRun:
        """Find one owner's build run from this reading's process table."""
        return self.activity.run(pid)


def local_reservation_row(record: ReservationRecord, evidence: SystemEvidence) -> records.Reservation:
    row = reservation_row(record)
    if "build_run" not in row:
        row["build_run"] = evidence.build_run(record.owner.pid)
        row["run_origin"] = records.FoundRun(row["build_run"])
    return row


def resolve_reservation_repository(row: records.Reservation, record: ReservationRecord) -> None:
    repository_name = record.queue_waiter.get("repository_name", record.repo)
    resolved_name = gate_repository_name(record.step, repository_name, record.worktree)
    if resolved_name != repository_name:
        row["queue_waiter"] = {**record.queue_waiter, "repository_name": resolved_name}


def read_system(plan: SystemReadingPlan, readings: Readings, proc: Proc, clock: Clock, *,
                reservation_reader: Callable[[ReservationRecord, records.Reservation, gate.StepLifetime,
                    dict[int, gate.ProcessIdentity], Path], records.StepMemory] = raw_reservation_memory) -> SystemEvidence:
    """Read operating-system evidence without access to mutable service state."""
    started_monotonic = clock.monotonic()
    now = clock.now()
    processes = proc.processes()
    activity = ScopeActivityReader(processes, proc.path,
        tuple(LiveBuildRun(place.run.pid, place.run.start_time, place.since) for place in plan.runs))
    lifetimes: dict[str, gate.StepLifetime] = {}
    reservations: dict[str, ReservationEvidence] = {}
    for record in plan.reservations:
        row = reservation_row(record)
        live = owner_may_be_live(proc.owner_start(record.owner.pid), record.owner.start_time)
        lifetime = proc.lifetime(row, live)
        lifetimes[record.episode] = lifetime
        memory = reservation_reader(record, row, lifetime, processes, proc.path)
        if isinstance(memory, records.MeasuredMemory):
            memory = replace(memory, promise=records.NoPromise(), observed_peak=0,
                             unknown_peak_promise=0, peak_history=records.NoPeakRecorded())
        scope = ""
        if record.sidecar:
            try:
                scope = Path(record.sidecar).read_text().strip()
            except OSError:
                pass
        reservations[record.episode] = ReservationEvidence(memory,
            sample_file(Path(record.path).with_suffix(".max")),
            sample_file(Path(record.path).with_suffix(".wave")), gate.observed_test_phase(row), scope)
    # Capture every scope before the loop applies current reservation ownership.
    membership = gate.ScopeMembershipPass()
    unowned = gate.unowned_slice_memory([], processes, proc.path,
        activity_reader=activity, ci_memory_slice=plan.config.ci_memory_slice, membership=membership)
    has_caller = plan.runs or any(isinstance(row.activity, ScopeProcesses) and row.activity.session_id for row in unowned)
    staff_members = records.queue_staff() if has_caller else records.NO_STAFF_LOOKUP

    def scope_caller(evidence: ScopeProcesses, unit: str = "") -> records.QueueCaller:
        # A scope with no recorded caller gets its owner from the family of its oldest process.
        if evidence.session_name or evidence.session_id or not evidence.members:
            return records.queue_caller(evidence.session_id, "", evidence.session_name, "",
                                        members=staff_members, unit=unit)
        family = records.family_owner(evidence.members[0].pid, proc.path)
        if isinstance(family, records.StaffOwner):
            return records.queue_caller("", family.member_id, family.name, "", members=staff_members, unit=unit)
        name = family.program if isinstance(family, records.OwnerNotGiven) else family.name
        return records.queue_caller(evidence.session_id, "", name, "", members=staff_members, unit=unit)

    unowned = tuple(replace(row, activity=replace(evidence, session_name=scope_caller(evidence).name))
                    if isinstance(evidence := row.activity, ScopeProcesses) else row for row in unowned)
    members: dict[str, frozenset[int]] = {}
    workers: dict[str, frozenset[int]] = {}
    for reading in unowned:
        if not reading.cgroup or reading.diagnostic:
            continue
        members[reading.cgroup] = membership.read(Path(reading.cgroup))
        if not isinstance(records.recorded_service_state(reading), NotServiceSlice):
            programs = gate.member_programs(members[reading.cgroup].intersection(processes), proc.path)
            workers[reading.cgroup] = frozenset(pid for pid, name in programs.items() if name == "Runner.Worker")
    scope_process_memory = {pid: gate.process_memory({pid}, proc.path)
                            for pid in {member for group in members.values() for member in group}}
    between: list[records.RunningStep] = []
    represented = {(row.activity.run.pid, row.activity.run.start_time) for row in unowned
                   if isinstance(row.activity, ScopeProcesses) and isinstance(row.activity.run, LiveBuildRun)}
    represented.update((record.run.pid, record.run.start_time) for record in plan.reservations
                       if isinstance(record.run, wire.RunIdentity))
    for place in plan.runs:
        run = place.run
        if (run.pid, run.start_time) in represented:
            continue
        identity = processes.get(run.pid)
        if identity is None or identity.start != run.start_time:
            continue
        evidence = activity.scope({run.pid})
        if not isinstance(evidence, ScopeProcesses):
            continue
        live_run = LiveBuildRun(run.pid, run.start_time, activity.started_at(run.pid) or place.since)
        tree = gate.process_tree({run.pid: run.start_time}, processes)
        measured = gate.process_memory(tree - scope_process_memory.keys(), proc.path)
        cached = [scope_process_memory[pid] for pid in tree & scope_process_memory.keys()]
        used = measured.bytes + sum(item.bytes for item in cached)
        swap = measured.swap_bytes + sum(item.swap_bytes for item in cached)
        caller = scope_caller(evidence, place.unit)
        memory = records.UnownedSliceMemory(used, swap_bytes=swap,
            pid=run.pid, activity=replace(evidence, run=live_run, session_name=caller.name))
        between.append(records.RunningStep(caller.session_id, caller.name, "between steps",
            evidence.folder, 0, memory, live_run, live_run.started_at, pid=run.pid, unit=caller.unit, item=place.item))
    host = readings.host()
    # Retain all pressure values so a pending policy can use the same reading.
    pressure_policy = replace(plan.config.policy,
        pressure=replace(plan.config.policy.pressure, full_avg10_limit=-1))
    pressure = readings.pressure(host if isinstance(host, records.HostMemory) else
                                 records.HostMemory(0, records.UnknownHostTotal()), pressure_policy)
    return SystemEvidence(now, started_monotonic, MappingProxyType(processes),
        MappingProxyType(lifetimes), MappingProxyType(reservations), activity,
        tuple(unowned), MappingProxyType(members), MappingProxyType(scope_process_memory), MappingProxyType(workers),
        tuple(between), host, pressure, tuple(readings.compilers()))


@dataclass(frozen=True)
class NoReadingFailure:
    """The reader has no exception for the loop."""


class SystemReader(Protocol):
    @property
    def latest(self) -> SystemEvidence: ...
    def update(self, plan: SystemReadingPlan) -> None: ...
    def request_read(self) -> None: ...
    def raise_failure(self) -> None: ...
    def close(self) -> None: ...


@dataclass(frozen=True)
class NoSystemReader:
    """Direct callers collect evidence before a pass; the serving loop uses a reader."""


class OperatingSystemReader:
    """One thread publishes complete readings at the existing pass cadence."""

    def __init__(self, plan: SystemReadingPlan, initial: SystemEvidence,
                 readings: Readings, proc: Proc, clock: Clock, wake: int, *,
                 traces: memory_trace.TraceCapture | memory_trace.TracesOff = memory_trace.TRACES_DISABLED) -> None:
        self.plan: SystemReadingPlan = plan
        self.reading: SystemEvidence = initial
        self.readings: Readings = readings
        self.proc: Proc = proc
        self.clock: Clock = clock
        self.wake: int = wake
        self.lock: threading.Lock = threading.Lock()
        self.stopped: threading.Event = threading.Event()
        self.requested: threading.Event = threading.Event()
        self.traces: memory_trace.TraceWorker | memory_trace.TracesOff = (
            memory_trace.TraceWorker(traces) if isinstance(traces, memory_trace.TraceCapture) else traces)
        self.failure: Exception | NoReadingFailure = NoReadingFailure()
        self.thread: threading.Thread = threading.Thread(target=self._read, name="admission-readings", daemon=True)
        self.thread.start()

    @property
    def latest(self) -> SystemEvidence:
        with self.lock:
            return self.reading

    def update(self, plan: SystemReadingPlan) -> None:
        with self.lock:
            faster = plan.waiting and not self.plan.waiting
            self.plan = plan
            if faster:
                self.requested.set()

    def request_read(self) -> None:
        with self.lock:
            self.requested.set()

    def _trace_worker_for(self, record: ReservationRecord) -> memory_trace.TraceWorker | None:
        if (isinstance(self.traces, memory_trace.TraceWorker) and isinstance(record.place, wire.LocalPlace)
                and record.sidecar and record.need >= 0):
            return self.traces
        return None

    def register_trace(self, record: ReservationRecord, argv: tuple[str, ...], host: str, wall: float,
                       command: tuple[str, ...]) -> None:
        worker = self._trace_worker_for(record)
        if worker is None:
            return
        shape: memory_trace.HanaTraceShape | memory_trace.GeneralTraceShape
        if records.is_hana(record.repo) and record.step == "nextest" and record.repo_identity and argv:
            if record.need == 0:
                return
            width = records.UnspecifiedTestWidth() if isinstance(record.test_width, records.NoTestWidth) else record.test_width
            shape = memory_trace.HanaTraceShape(host, record.repo_identity, argv, width)
        else:
            step = record.step
            if step in GATE_STEPS:
                repo = record.repo_identity or gate_repository_name(step, record.repo, record.worktree)
                shape = gate_trace_shape(host, repo, step, record.gate_job, argv, command)
            else:
                repo = record.repo_identity or record.worktree or record.repo
                shape = memory_trace.GeneralTraceShape(host, repo, step, argv)
        worker.start(memory_trace.TraceGrant(record.reservation_id, shape, reservation_row(record),
                                             wall, self.clock.monotonic(), record.trace_sampling))

    def release_trace(self, record: ReservationRecord, ending: ReservationEnding,
                      wall: float) -> None:
        if (worker := self._trace_worker_for(record)) is not None:
            status = ending.status if isinstance(ending, ReleaseStatus) else memory_trace.ExitStatusUnavailable()
            worker.release(record.reservation_id, wall, status)

    def record_trace_reserves(self, explanation: records.QueueExplanation) -> None:
        if isinstance(self.traces, memory_trace.TraceWorker):
            running = (entry for entry in explanation.running if records.running_has_reservation(entry.step))
            reserves = {row["reservation_id"]: entry.promise for row, entry in
                        zip(explanation.decided_from.reservations, running, strict=True)
                        if records.is_hana(row["repo"]) and row["step"] == "nextest" and row.get("scoped", False)
                        and "reservation_id" in row and isinstance(entry.step.measured, records.MeasuredMemory)
                        and isinstance(entry.step.measured.peak_history, records.TestPhaseStarted)}
            if reserves:
                self.traces.record_reserves(reserves)

    def raise_failure(self) -> None:
        with self.lock:
            failure, self.failure = self.failure, NoReadingFailure()
        if isinstance(failure, Exception):
            raise failure

    def _read(self) -> None:
        last_read = self.clock.monotonic()
        while not self.stopped.is_set():
            with self.lock:
                plan = self.plan
            interval = plan.config.waiting_pass_seconds if plan.waiting else plan.config.running_pass_seconds
            full_deadline = last_read + interval
            _ = self.requested.wait(max(0.0, full_deadline - self.clock.monotonic()))
            if self.stopped.is_set():
                break
            with self.lock:
                self.requested.clear()
                plan = self.plan
            # The interval counts from the start of a read, so readings, and the passes they run, stay one interval apart.
            last_read = self.clock.monotonic()
            try:
                reading = read_system(plan, self.readings, self.proc, self.clock)
            except Exception as error:
                with self.lock:
                    self.failure = error
            else:
                with self.lock:
                    self.reading = reading
            os.eventfd_write(self.wake, 1)

    def close(self) -> None:
        self.stopped.set()
        self.requested.set()
        self.thread.join()
        if isinstance(self.traces, memory_trace.TraceWorker):
            self.traces.close()


@dataclass(frozen=True)
class DispatchEvidenceProbe:
    """The probe reads dispatch ownership for one saved assignment outside the service loop."""
    key: placement.HostEvidenceKey
    saved: records.SavedPlacementAssignment
    read: Callable[[], placement.DispatchPathState | wire.ExecutionReport] = field(compare=False)


@dataclass(frozen=True)
class DispatchEvidence:
    """The reading applies only to the saved assignment that requested it."""
    saved: records.SavedPlacementAssignment
    result: placement.DispatchPathState | wire.ExecutionReport
    observed_at: float
    observed_monotonic: float


@dataclass(frozen=True)
class MacDiskRecoveryPendingEvidence(placement.FreshHostEvidence):
    """The Mac stays excluded while disk recovery runs."""

    disk: offload.MacDiskShort = field(kw_only=True)


@dataclass(frozen=True)
class MacLinuxProbeEvidence(placement.FreshHostEvidence):
    route: GuestProbeRoute = field(kw_only=True)


@dataclass(frozen=True)
class MacLinuxProbeFailureEvidence(MacLinuxProbeEvidence):
    """The guest probe could not connect or timed out."""


@dataclass(frozen=True)
class GuestProbeOutage:
    """Measure the grace period in the current service process."""

    fence: MacOutageFence
    started_monotonic: float


@dataclass(frozen=True)
class _MacHostExcluded:
    reason: str


type _MacStepPolicy = eligibility.KnownRepository | target_config.ExcludedTarget | placement.HostEvidenceUnavailable


def _read_mac_mirror_root_eligibility() -> placement.AllowedHost | placement.TemporaryExclusion:
    from scripts.mac_test import offload

    try:
        _ = offload.mac_mirror_root()
    except conf.Unusable as error:
        return placement.TemporaryExclusion(str(error))
    return placement.AllowedHost()


@dataclass(frozen=True)
class _MacHostReading:
    observed_at: float
    settings: eligibility.SshProbeSettings
    policies: dict[placement.HostEvidenceKey, _MacStepPolicy]
    claims: tuple[HeldClaim, ...]
    probed_claims: dict[Path, tuple[HeldClaim, offload.MacClaimProbe]]
    probe: offload.MacHostProbeSnapshot | _MacHostExcluded

    @cached_property
    def mirror_root_eligibility(self) -> placement.AllowedHost | placement.TemporaryExclusion:
        return _read_mac_mirror_root_eligibility()


@dataclass(frozen=True)
class _MacHostUnreadable:
    observed_at: float
    reason: str


@dataclass(frozen=True)
class _MacHostNotRead:
    pass


@dataclass
class _MacHostProbeCycle:
    observed_at: float
    refresh_generation: int
    keys: tuple[placement.HostEvidenceKey, ...]
    reading: _MacHostReading | _MacHostUnreadable | _MacHostNotRead = _MacHostNotRead()


@dataclass(frozen=True)
class _ReadProviderPerKey:
    pass


_MAC_HOST_PROBE_CYCLE: ContextVar[_MacHostProbeCycle | _ReadProviderPerKey] = ContextVar(
    "mac_host_probe_cycle", default=_ReadProviderPerKey())


_FileStamp = tuple[int, int, int] | None


def _file_stamp(path: Path) -> _FileStamp:
    try:
        status = path.stat()
    except OSError:
        return None
    return status.st_ino, status.st_mtime_ns, status.st_size


@dataclass
class SampleReader[Sample]:
    """Read a sample file again only after a writer replaced it."""
    sample_path: Callable[[Path], Path]
    load: Callable[[Path], Sample]
    kept: dict[Path, tuple[_FileStamp, Sample]] = field(default_factory=dict)
    used: set[Path] = field(default_factory=set)

    def read(self, sidecar: Path) -> Sample:
        self.used.add(sidecar)
        # Stamp before the read: a change after the read gives a new stamp at the next read.
        stamp = _file_stamp(self.sample_path(sidecar))
        kept = self.kept.get(sidecar)
        if kept is None or stamp is None or kept[0] != stamp:
            kept = self.kept[sidecar] = stamp, self.load(sidecar)
        return kept[1]

    def end_reading(self) -> None:
        """Drop the samples that this reading did not use."""
        self.kept = {sidecar: kept for sidecar, kept in self.kept.items() if sidecar in self.used}
        self.used.clear()


def _global_git_configs() -> tuple[Path, ...]:
    home = Path.home()
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    named = tuple(Path(os.environ[name]) for name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM") if os.environ.get(name))
    return home / ".gitconfig", xdg / "git" / "config", Path("/etc/gitconfig"), *named


@dataclass
class _GitConfigFacts:
    """The facts of the Git config files that a repository identity read depends on."""
    includes: list[Path] = field(default_factory=list)
    origins: list[str] = field(default_factory=list)
    rewrites: list[tuple[str, str]] = field(default_factory=list)


_SECTION = re.compile(r'^\[\s*([A-Za-z0-9.-]+)(?:\s+"((?:[^"\\]|\\.)*)")?\s*\]')


def _config_value(text: str) -> str:
    value = text.strip()
    if value.startswith('"'):
        return value[1:].split('"', 1)[0]
    return re.split(r"\s[#;]", value, maxsplit=1)[0].strip()


def _read_git_config(path: Path, facts: _GitConfigFacts) -> None:
    """Add the include paths, the origin URLs and the URL rewrites of one config file.

    Every conditional include counts, so the files are a superset of what Git reads.
    """
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    section, subsection = "", ""
    for line in lines:
        text = line.strip()
        match = _SECTION.match(text)
        if match is not None:
            name = match.group(1).lower()
            section, _, dotted = name.partition(".")
            subsection = match.group(2) if match.group(2) is not None else dotted
            text = text[match.end():].strip()
        key, equals, value = text.partition("=")
        key = key.strip().lower()
        if not equals or not key:
            continue
        value = _config_value(value)
        if section in ("include", "includeif") and key == "path" and value:
            included = Path(value).expanduser()
            facts.includes.append(included if included.is_absolute() else path.parent / included)
        elif section == "remote" and subsection == "origin" and key == "url":
            facts.origins.append(value)
        elif section == "url" and key == "insteadof" and subsection:
            facts.rewrites.append((value, subsection))


def _read_git_configs(paths: Iterable[Path], files: set[Path], facts: _GitConfigFacts) -> None:
    pending = list(paths)
    while pending:
        path = pending.pop()
        if path in files:
            continue
        files.add(path)
        start = len(facts.includes)
        _read_git_config(path, facts)
        pending.extend(facts.includes[start:])


def _identity_files(worktree: str) -> set[Path]:
    """Name every file that a repository identity read of this worktree depends on, without a Git process.

    The files are the checkout link, each repository config with its includes, the alternates file,
    and the same files of each lender and each local origin.
    """
    files: set[Path] = {Path(worktree) / ".git"}
    global_facts = _GitConfigFacts()
    _read_git_configs(_global_git_configs(), files, global_facts)
    common = repository.git_common_dir(worktree)
    pending: list[tuple[str, str]] = [] if common is None else [(common, worktree)]
    seen: set[str] = set()
    while pending:
        common, directory = pending.pop()
        if common in seen:
            continue
        seen.add(common)
        shared = Path(common)
        files.add(shared / repository.ALTERNATES_FILE)
        facts = _GitConfigFacts(rewrites=list(global_facts.rewrites))
        _read_git_configs((shared / "config", shared / "config.worktree"), files, facts)
        lender = repository.borrowed_git_dir(common)
        if lender is not None:
            pending.append((lender, str(Path(lender).parent)))
        origins = set(facts.origins)
        origins.update(base + origin.removeprefix(prefix) for origin in facts.origins
                       for prefix, base in facts.rewrites if prefix and origin.startswith(prefix))
        for origin in origins:
            for base in {directory, str(shared.parent)}:
                source = repository.local_origin_git_dir(origin, base)
                if source is not None:
                    pending.append((source, str(Path(source).parent)))
    return files


@dataclass(frozen=True)
class _SavedIdentity[T]:
    paths: tuple[Path, ...]
    stamps: tuple[_FileStamp, ...]
    identity: T


class RepositoryIdentities:
    """Keep the repository identity of each worktree for the service life.

    Each read starts Git processes. A change in any file the read depends on reads it again.
    """

    def __init__(self) -> None:
        self.lock: threading.Lock = threading.Lock()
        self.mac_identities: dict[str, _SavedIdentity[claim_state.ResolvedMacMirror | claim_state.WholeMacScope]] = {}
        self.identities: dict[str, _SavedIdentity[eligibility.RepositoryIdentity]] = {}

    @staticmethod
    def _paths(worktree: str) -> tuple[Path, ...]:
        return tuple(sorted(_identity_files(worktree)))

    def _read[T](self, saved: dict[str, _SavedIdentity[T]], worktree: str, read: Callable[[], T]) -> T:
        with self.lock:
            entry = saved.get(worktree)
        if entry is not None and tuple(_file_stamp(path) for path in entry.paths) == entry.stamps:
            return entry.identity
        paths = self._paths(worktree)
        stamps = tuple(_file_stamp(path) for path in paths)
        identity = read()
        with self.lock:
            saved[worktree] = _SavedIdentity(paths, stamps, identity)
        return identity

    def mac_identity(self, worktree: str) -> claim_state.ResolvedMacMirror | claim_state.WholeMacScope:
        """Read the Mac mirror identity of a worktree."""
        from scripts.mac_test import claim_state

        return self._read(self.mac_identities, worktree, partial(claim_state.mac_repository_identity, worktree))

    def identity(self, worktree: str) -> eligibility.RepositoryIdentity:
        """Read the repository identity of a worktree."""
        from scripts.mac_test import eligibility

        return self._read(self.identities, worktree, partial(eligibility.repository_identity, Path(worktree)))


class GuestProbeResult(Enum):
    """The result of the last completed placement probe for a guest."""

    NEVER_PROBED = auto()
    ANSWERED = auto()
    NO_ANSWER = auto()


@dataclass(frozen=True)
class MacDiskRecovery:
    """The disk shortage and the thread that runs its sweep."""

    disk: offload.MacDiskShort
    controller: offload.ProcessController
    thread: threading.Thread


def _waits_for_mac_berth(reason: str) -> bool:
    return reason == MAC_BERTH_INSTALL_PENDING or reason.startswith(MAC_BERTH_INSTALL_FAILED + ": ")


@dataclass(frozen=True)
class MacBerthInstall:
    controller: offload.ProcessController
    thread: threading.Thread


@dataclass(frozen=True)
class MacBerthInputs:
    """The main commits that the Mac install builds from; a new commit starts a stopped install again."""

    cargo_liner: str
    claude: str


def _mac_berth_inputs(claude_head: str) -> MacBerthInputs:
    """Pair the Mac's ~/.claude commit from the probe with cargo-liner main.

    install.sh runs from the Mac's ~/.claude copy, which can lag natedev main, so the Mac commit is the input.
    A cargo-liner merge pushes from natedev, so the origin/main ref of natedev is current; the install fetches it on the Mac.
    """
    try:
        cargo_liner = subprocess.check_output(
            ["git", "-C", str(Path.home() / "rust" / "cargo-liner"), "rev-parse", "--verify", "--quiet",
             "refs/remotes/origin/main"], stderr=subprocess.DEVNULL, text=True, timeout=2).strip()
    except (OSError, subprocess.SubprocessError):
        cargo_liner = "unavailable"
    return MacBerthInputs(cargo_liner, claude_head)


@dataclass(frozen=True)
class MacOffProbe:
    controller: offload.ProcessController
    thread: threading.Thread
    result: Future[MacOffReading | None]


@dataclass
class MacOffWatch:
    """The probe and the return alert of one Mac while its switch is off."""
    reading: MacOffReading | NoMacOffReading = field(default_factory=NoMacOffReading)
    probe: MacOffProbe | None = None
    probe_discarded: bool = False
    delivery: Future[bool] | None = None


@dataclass(frozen=True)
class NoMacDiskReading:
    """No probe has measured free space after the sweep."""


@dataclass(frozen=True)
class MacDiskReading:
    probe_started: int
    free_gib: float


@dataclass(frozen=True)
class MacDiskShortage:
    disk: offload.MacDiskShort
    since: int
    reading: MacDiskReading | NoMacDiskReading = NoMacDiskReading()


PROBE_UNREACHABLE = "unreachable"


@dataclass
class ProbeCall:
    """One probe call on its own thread. Only that thread writes the answer."""

    done: threading.Event = field(default_factory=threading.Event)
    answer: placement.HostEvidence | Exception | None = None


class HostEvidenceWorker:
    """One target reader publishes evidence without blocking the service loop."""

    def __init__(self, key: placement.HostEvidenceKey,
                 probe: Callable[[placement.HostEvidenceKey], placement.HostEvidence],
                 clock: Clock, wake: int, interval: float, *, timeout: float,
                 launch_gate: command_capture.CaptureLaunchGate | None = None) -> None:
        self.key: placement.HostEvidenceKey = key
        self.probe: Callable[[placement.HostEvidenceKey], placement.HostEvidence] = probe
        self.clock: Clock = clock
        self.wake: int = wake
        self.interval: float = interval
        self.lock: threading.RLock = threading.RLock()
        self.observations: dict[placement.HostEvidenceKey, placement.HostEvidence] = {}
        self.guest_probe_results: dict[GuestSshIdentity, GuestProbeResult] = {}
        self.guest_outages: dict[GuestProbeRoute, GuestProbeOutage] = {}
        self.dispatch_probes: dict[str, DispatchEvidenceProbe] = {}
        self.dispatch_observations: dict[str, DispatchEvidence] = {}
        # The count of readings published from outside the probe, per key; a probe that started before one does not replace it.
        self.publications: dict[placement.HostEvidenceKey, int] = {}
        self.due: dict[placement.HostEvidenceKey, float] = {key: 0.0}
        self.subscriptions: dict[placement.HostEvidenceKey, object] = {key: object()}
        # The probe time limit of each key; a call that passes it plus one pass gives an unreachable reading.
        self.timeouts: dict[placement.HostEvidenceKey, float] = {key: timeout}
        self.probe_call: ProbeCall | None = None
        self.refresh_generation: int = 0
        self.stopped: threading.Event = threading.Event()
        self.requested: threading.Event = threading.Event()
        self.probe_controller: offload.ProcessController | None = None
        if key.destination.provider in ("mac", "ssh"):
            from scripts.mac_test import offload

            self.probe_controller = offload.ProcessController(launch_gate=launch_gate)
        self.thread: threading.Thread = threading.Thread(target=self._read, name="placement-evidence-" + key.destination.target, daemon=True)
        self.thread.start()

    def evidence(self, key: placement.HostEvidenceKey) -> placement.HostEvidence:
        with self.lock:
            return self.observations.get(key, placement.HostEvidenceUnavailable(key, self.clock.now(), "not read"))

    def seed_cached_evidence(self, evidence: placement.HostEvidence) -> None:
        """Keep a probe answer if it arrived during registration."""
        with self.lock:
            _ = self.observations.setdefault(evidence.key, evidence)

    def publish(self, evidence: placement.HostEvidence, observed_monotonic: float) -> None:
        with self.lock:
            self.publications[evidence.key] = self.publications.get(evidence.key, 0) + 1
            self._publish_evidence(evidence, observed_monotonic)

    def _publish_evidence(self, evidence: placement.HostEvidence, observed_monotonic: float) -> None:
        """Update the outage guard for each probe before the next probe can replace it."""
        self.observations[evidence.key] = evidence
        if not isinstance(evidence, MacLinuxProbeEvidence):
            return
        outage = self.guest_outages.get(evidence.route)
        if outage is None and isinstance(evidence, MacLinuxProbeFailureEvidence):
            self.guest_outages[evidence.route] = GuestProbeOutage(
                MacOutageFence(self.clock.now()), self.clock.monotonic())
        elif outage is not None and evidence.probe_answered and observed_monotonic > outage.started_monotonic:
            del self.guest_outages[evidence.route]

    def guest_outage(self, route: GuestProbeRoute) -> GuestProbeOutage | None:
        with self.lock:
            return self.guest_outages.get(route)

    def guest_outage_for(self, saved: records.SavedPlacementAssignment) -> GuestProbeOutage | None:
        """Use an outage only when its route matches the attempt's launch route."""
        assignment = saved.assignment
        attempt = execution_identity.attempt_key(assignment.episode, assignment.attempt)
        with self.lock:
            evidence = self.dispatch_observations.get(attempt)
            if evidence is not None and evidence.saved == saved and isinstance(evidence.result, GuestDispatchPending):
                return self.guest_outage(evidence.result.route)
            return None

    def guest_evidence(self, key: placement.HostEvidenceKey, guest: GuestSshIdentity,
                       check: Callable[[placement.HostEvidence], placement.HostEvidence]
                       ) -> tuple[placement.HostEvidence, GuestProbeResult]:
        """Read the guest evidence and the last probe result under the same lock."""
        with self.lock:
            current = self.observations.get(key, placement.HostEvidenceUnavailable(key, self.clock.now(), "not read"))
            return check(current), self.guest_probe_results.get(guest, GuestProbeResult.NEVER_PROBED)

    def dispatch_pending(self, probe: DispatchEvidenceProbe) -> bool:
        """Keep the attempt until the worker confirms settlement."""
        return self.dispatch_settlement(probe) is None

    def dispatch_settlement(self, probe: DispatchEvidenceProbe) -> DispatchEvidence | None:
        """Request a reading and return the exact settlement evidence."""
        assignment = probe.saved.assignment
        attempt = execution_identity.attempt_key(assignment.episode, assignment.attempt)
        with self.lock:
            previous = self.dispatch_probes.get(attempt)
            if previous != probe:
                self.dispatch_probes[attempt] = probe
                _ = self.dispatch_observations.pop(attempt, None)
                self.due[probe.key] = float('-inf')
                self.requested.set()
            return self._settled_dispatch(probe.saved, attempt)

    def observed_settlement_time(self, saved: records.SavedPlacementAssignment, attempt: str) -> float | None:
        with self.lock:
            observed = self._settled_dispatch(saved, attempt)
            return None if observed is None else observed.observed_at

    def _settled_dispatch(self, saved: records.SavedPlacementAssignment, attempt: str) -> DispatchEvidence | None:
        observed = self.dispatch_observations.get(attempt)
        if (observed is not None and observed.saved == saved
                and isinstance(observed.result, placement.DispatchPathSettled)
                and (is_mac_linux_guest(saved.assignment.destination)
                     or time.monotonic() - observed.observed_monotonic <= self.interval)):
            return observed
        return None

    def recovered_dispatch(self, saved: records.SavedPlacementAssignment) -> wire.ExecutionReport | placement.NoTerminalReport:
        """Read the settled report for the same saved assignment."""
        assignment = saved.assignment
        attempt = execution_identity.attempt_key(assignment.episode, assignment.attempt)
        with self.lock:
            observed = self.dispatch_observations.get(attempt)
            if observed is not None and observed.saved == saved and isinstance(observed.result, wire.ExecutionReport):
                return observed.result
        return placement.NoTerminalReport()

    def forget_dispatch(self, attempt_key: str) -> None:
        """Remove the probe and reading for a closed attempt."""
        with self.lock:
            _ = self.dispatch_probes.pop(attempt_key, None)
            _ = self.dispatch_observations.pop(attempt_key, None)

    def request(self, key: placement.HostEvidenceKey, timeout: float) -> None:
        with self.lock:
            self.timeouts[key] = timeout
            if key in self.due:
                return
            self.due[key] = 0.0
            self.subscriptions[key] = object()
        self.requested.set()

    def expedite(self, key: placement.HostEvidenceKey) -> None:
        """Probe this key before every other due key."""
        with self.lock:
            if key not in self.due:
                return
            self.due[key] = float("-inf")
        self.requested.set()

    def expedite_all(self) -> None:
        """Request a new probe of each subscribed key."""
        with self.lock:
            if self.stopped.is_set():
                return
            self.refresh_generation += 1
            for key in self.due:
                self.due[key] = float("-inf")
        self.requested.set()

    def remove(self, key: placement.HostEvidenceKey) -> None:
        with self.lock:
            _ = self.due.pop(key, None)
            _ = self.subscriptions.pop(key, None)
            _ = self.timeouts.pop(key, None)
            _ = self.observations.pop(key, None)
            _ = self.publications.pop(key, None)
            for attempt, probe in tuple(self.dispatch_probes.items()):
                if probe.key == key:
                    del self.dispatch_probes[attempt]
                    _ = self.dispatch_observations.pop(attempt, None)
        self.requested.set()

    def _next_ready(self, now: float) -> tuple[placement.HostEvidenceKey, object] | float | None:
        """Return the earliest due key and its subscription, or the delay until a key is due."""
        ready = min(((due, order, key) for order, (key, due) in enumerate(self.due.items()) if due <= now),
                    default=None)
        if ready is not None:
            return ready[2], self.subscriptions[ready[2]]
        return max(0.0, min(self.due.values()) - now) if self.due else None

    def _read(self) -> None:
        while not self.stopped.is_set():
            self.requested.clear()
            with self.lock:
                if self.stopped.is_set():
                    return
                ready = self._next_ready(time.monotonic())
            if not isinstance(ready, tuple):
                _ = self.requested.wait(ready)
            elif ready[0].destination.provider == "mac":
                if not self._probe_mac_cycle(ready[0]):
                    return
            elif not self._probe(*ready):
                return

    def _probe_mac_cycle(self, first: placement.HostEvidenceKey) -> bool:
        """Update every key that uses the same Mac connection and settings."""
        with self.lock:
            generation = self.refresh_generation
            subscription = self.subscriptions.get(first)
            if subscription is None:
                return True
            keys = {first: subscription}
            keys.update({key: subscription for key, subscription in self.subscriptions.items()
                         if (key.destination.host == first.destination.host
                             and key.configuration_generation == first.configuration_generation
                             and key.settings == first.settings)})
        token = _MAC_HOST_PROBE_CYCLE.set(_MacHostProbeCycle(self.clock.now(), generation, tuple(keys)))
        try:
            for key, subscription in keys.items():
                with self.lock:
                    if self.stopped.is_set():
                        return False
                    if self.refresh_generation != generation:
                        break
                    if self.subscriptions.get(key) is not subscription:
                        continue
                if not self._probe(key, subscription):
                    return False
        finally:
            _MAC_HOST_PROBE_CYCLE.reset(token)
        return True

    def _probe(self, key: placement.HostEvidenceKey, subscription: object) -> bool:
        """Probe one key and publish its evidence. Return False when the worker stops."""
        with self.lock:
            cycle = _MAC_HOST_PROBE_CYCLE.get()
            refresh_generation = (cycle.refresh_generation if isinstance(cycle, _MacHostProbeCycle)
                                  else self.refresh_generation)
            publications = self.publications.get(key, 0)
        observed_at = self.clock.now()
        observed_monotonic = self.clock.monotonic()
        try:
            evidence = self._call_probe(key)
            if evidence.key != key:
                raise ValueError("provider evidence has a different policy key")
            if isinstance(evidence, placement.FreshHostEvidence):
                evidence = replace(evidence, observed_at=min(evidence.observed_at, observed_at))
        except Exception as error:
            evidence = placement.HostEvidenceUnavailable(key, self.clock.now(), str(error))
        guest = is_mac_linux_guest(key.destination)
        with self.lock:
            if self.stopped.is_set():
                return False
            if isinstance(evidence, MacLinuxProbeEvidence):
                from scripts.build_targets.mac_linux import GuestSshIdentity

                # A completed probe still counts after its policy key goes away.
                identity = GuestSshIdentity(evidence.route.ssh_hops, evidence.route.guest_user)
                self.guest_probe_results[identity] = (GuestProbeResult.ANSWERED
                    if isinstance(evidence.eligibility, placement.AllowedHost) else GuestProbeResult.NO_ANSWER)
            if self.subscriptions.get(key) is not subscription:
                return True
            if guest and not self._published_since(key, publications):
                # Record the guest answer before settlement can delay it.
                # Only a reading published during the probe stops it: a wall clock step must not drop a guest answer.
                self._publish_evidence(evidence, observed_monotonic)
            read_launch_route = guest and bool(self.guest_outages)
            dispatches = tuple((attempt, probe) for attempt, probe in self.dispatch_probes.items() if probe.key == key)
        dispatches_read: list[tuple[str, DispatchEvidenceProbe, DispatchEvidence]] = []
        for attempt, probe in dispatches:
            try:
                result = probe.read()
                claim = probe.saved.provider
                if (read_launch_route and isinstance(result, placement.DispatchPathPending)
                        and isinstance(claim, placement.ProviderClaimReference)
                        and (route := _guest_launch_route(claim)) is not None):
                    result = GuestDispatchPending(result.reason, route)
            except Exception:
                result = placement.DispatchPathPending('The dispatch evidence is unavailable')
            dispatches_read.append((attempt, probe, DispatchEvidence(probe.saved, result, self.clock.now(), time.monotonic())))
        with self.lock:
            if self.subscriptions.get(key) is not subscription:
                return True
            current = self.observations.get(key)
            # A reading published after this probe started is newer, so this probe does not replace it.
            # The count catches a reading with the same clock time as the probe start.
            superseded = (self._published_since(key, publications)
                          or (current is not None and current.observed_at > observed_at))
            repeated = not guest and not dispatches_read and repeated_answer(current, evidence)
            if not guest and not superseded:
                self._publish_evidence(evidence, observed_monotonic)
            for attempt, probe, observed in dispatches_read:
                if (self.dispatch_probes.get(attempt) is probe
                        and (not is_mac_linux_guest(probe.saved.assignment.destination)
                             or self._settled_dispatch(probe.saved, attempt) is None)):
                    self.dispatch_observations[attempt] = observed
            if refresh_generation == self.refresh_generation:
                self.due[key] = time.monotonic() + self.interval
            if self.stopped.is_set():
                return False
            if repeated:
                # The answer did not change, so the next due pass reads it without an early pass.
                return True
            try:
                os.eventfd_write(self.wake, 1)
            except OSError:
                return False
        return True

    def _published_since(self, key: placement.HostEvidenceKey, publications: int) -> bool:
        """Return whether a reading was published after the probe read the count. Call it with the lock held."""
        return self.publications.get(key, 0) != publications

    def close(self) -> None:
        with self.lock:
            self.stopped.set()
        self.requested.set()
        if self.probe_controller is not None:
            self.probe_controller.close_captures()

    def _call_probe(self, key: placement.HostEvidenceKey) -> placement.HostEvidence:
        """End each probe call at its time limit plus one pass with an unreachable reading.

        The call runs on its own thread, which holds no worker lock and writes only its own ProbeCall.
        A late answer is dropped. No second call starts while a late call still runs.
        """
        late = self.probe_call
        if late is not None and not late.done.is_set():
            return placement.HostEvidenceUnavailable(key, self.clock.now(), PROBE_UNREACHABLE)
        with self.lock:
            limit = self.interval + self.timeouts.get(key, 0.0)
        call = ProbeCall()
        self.probe_call = call
        context = copy_context()
        threading.Thread(target=context.run, args=(self._answer_probe, call, key),
                         name="placement-evidence-call-" + key.destination.target, daemon=True).start()
        if not call.done.wait(limit):
            if self.probe_controller is not None:
                # Stop the command that the late call waits on, so its thread can end.
                self.probe_controller.stop()
            return placement.HostEvidenceUnavailable(key, self.clock.now(), PROBE_UNREACHABLE)
        answer = call.answer
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            raise ValueError("the probe call ended without an answer")
        return answer

    def _answer_probe(self, call: ProbeCall, key: placement.HostEvidenceKey) -> None:
        try:
            with self.probe_controller.own_captures() if self.probe_controller is not None else nullcontext():
                call.answer = self.probe(key)
        except Exception as error:
            call.answer = error
        finally:
            call.done.set()


def repeated_answer(previous: placement.HostEvidence | None, evidence: placement.HostEvidence) -> bool:
    """Return whether a reading repeats the answer before it, with only a new observation time.

    A repeated answer, an allowed host too, needs no early pass: the next due pass reads it. A changed answer wakes the loop at once.
    """
    return (isinstance(previous, placement.FreshHostEvidence) and isinstance(evidence, placement.FreshHostEvidence)
            and replace(previous, observed_at=evidence.observed_at) == evidence)


def is_box_destination(destination: placement.PlacementDestination) -> bool:
    return destination.provider == "ssh" and is_box_target(destination.target)


def is_hana_gpu_destination(destination: placement.PlacementDestination) -> bool:
    return destination.provider == "ssh" and destination.target == "hana-gpu"


def hana_gpu_samples(sidecar: Path, consumed_at: float
                     ) -> tuple[progress.ProgressCounter | progress.NoCounter, remote_use.RemoteUse | remote_use.NoRemoteUse]:
    """Read samples from the current launch."""
    use = remote_use.read(sidecar)
    if isinstance(use, remote_use.RemoteUse) and use.at < consumed_at:
        use = remote_use.NoRemoteUse("the remote use record predates the GPU launch")
    return remote_use.current_counter(sidecar, consumed_at), use


def hana_gpu_region_busy_reason(region: Pinned) -> str:
    return f"Hana GPU region {region.value} is busy"


def hana_cpu_request(request: wire.PlacementRequest) -> bool:
    from scripts.aws_target.hana_placement_adapter import GpuCargoCommand, gpu_cargo_command

    kind = request.constraints.command_kind
    cargo = gpu_cargo_command(kind, request.constraints.command) if isinstance(kind, str) else None
    return isinstance(cargo, GpuCargoCommand) and cargo.standard_spot


def hana_gpu_capacity(region: PinValue, grants: Mapping[str, PinValue], slots: int,
                      evidence: placement.HostEvidence | placement.EvidenceNeeded, *,
                      earlier_grant_ids: Iterable[str] = (), test_slots: int | None = None,
                      cpu_grants: Collection[str] = ()) -> placement.HostEligibility:
    """Exclude earlier grants and count every provider claim."""
    from scripts.aws_target.hana_placement_adapter import HanaGpuLaneEvidence, count_hana_gpu_test_claims

    claims = dict(grants)
    for grant_id in claims.keys() & earlier_grant_ids:
        del claims[grant_id]
    if isinstance(evidence, placement.FreshHostEvidence):
        for claim in (*evidence.claims, *evidence.cleanup_claims):
            claim_id = claim.reference.claim_id
            _ = claims.setdefault(claim_id, grants.get(claim_id, UNPINNED))
    if isinstance(evidence, placement.HanaGpuHostEvidence):
        claims.update(evidence.claim_regions)
    jobs = dict(evidence.claim_jobs) if isinstance(evidence, HanaGpuLaneEvidence) else {}
    for claim_id in jobs:
        _ = claims.setdefault(claim_id, UNPINNED)
    if len(claims) >= slots:
        return placement.TemporaryExclusion(placement.HANA_GPU_RUN_LIMIT_WAIT)
    if test_slots is not None:
        test_claims = count_hana_gpu_test_claims(jobs.values())
        tests_without_job = sum(claim_id not in cpu_grants for claim_id in claims if claim_id not in jobs)
        if test_claims + tests_without_job >= test_slots:
            return placement.TemporaryExclusion("busy")
    if not isinstance(region, Pinned):
        return placement.AllowedHost()

    try:
        settings = replace(_provider_configuration().read("cloud_gate"), repository_allowed=True)
        region_limit = settings.whole("hana_gpu_runs_per_region")
    except (OSError, conf.Unusable) as error:
        return placement.EvidenceNeeded(str(error))
    if sum(held == region for held in claims.values()) >= region_limit:
        return placement.TemporaryExclusion(hana_gpu_region_busy_reason(region))
    return placement.AllowedHost()


def same_remote_resource(first: placement.PlacementDestination, second: placement.PlacementDestination) -> bool:
    """Check if the queue must grant these destinations one at a time."""
    from scripts.mac_test.mac_test import scopes_overlap

    return (first.provider == second.provider and first.target == second.target
            and not is_box_destination(first)
            and scopes_overlap(first.scope, second.scope, mac=first.provider == "mac"))


def _waits_for_lost_mac(request: wire.PlacementRequest, destination: placement.PlacementDestination,
                        eligibility: placement.HostEligibility) -> bool:
    """Check if a macOS-only step waits until the Mac answers after a lost run."""
    return (destination.target == "mac" and isinstance(request.constraints.selection, placement.MacOnlyHost)
            and eligibility == placement.TemporaryExclusion(placement.MAC_OUTAGE_WAIT))


def _hold_exclusion(request: wire.PlacementRequest, destination: placement.PlacementDestination,
                    eligibility: placement.HostEligibility) -> bool:
    """Check if an exclusion permits one more remote probe while the request keeps its place."""
    if not isinstance(eligibility, placement.TemporaryExclusion):
        return False
    if eligibility.reason == "busy" or _waits_for_lost_mac(request, destination, eligibility):
        return True
    if destination.provider != "mac" or destination.target != "mac" or eligibility.reason not in (
            "blocked", "backoff", "unreachable"):
        return False
    # A waiting Mac route or Mac pin keeps its place. A macos fact request keeps its refusal.
    selection, route = request.constraints.selection, request.route
    if isinstance(selection, placement.PinnedHost):
        return selection.target == "mac"
    return isinstance(selection, placement.ConfiguredOrder) and (
        isinstance(route, target_config.MacOnly) or isinstance(route, target_config.PinnedTarget) and route.target == "mac")


@dataclass(frozen=True)
class PlacementHold:
    """A remote wait and the reading that can start or end its hold."""

    episode: str
    destination: placement.PlacementDestination
    key: placement.HostEvidenceKey
    observed_at: float
    answered: bool


@dataclass(frozen=True)
class MacBusyHold:
    """A busy reading that holds the same Mac destination."""

    key: placement.HostEvidenceKey
    observed_at: float


@dataclass(frozen=True)
class PlacementPassWait:
    """A candidate reason from the last placement pass."""

    reason: str
    row_only: bool = False


@dataclass(frozen=True)
class PlacementAssignmentWait:
    """An assignment that publication checks before it shows a hold."""

    assignment: placement.PlacementAssignment


type PlacementCandidateWait = PlacementPassWait | PlacementAssignmentWait


@dataclass(frozen=True)
class MacCopyStopNeeded:
    """Keep the assignment hold and ask the grant pass to stop the copies."""

    wait: PlacementAssignmentWait
    copies: tuple[HeldClaim, ...]


@dataclass(frozen=True)
class HostEvidenceReader:
    """Retain each policy key while one target worker owns the probes."""

    key: placement.HostEvidenceKey
    worker: HostEvidenceWorker
    timeout: float

    @property
    def latest(self) -> placement.HostEvidence:
        return self.worker.evidence(self.key)

    @property
    def thread(self) -> threading.Thread:
        return self.worker.thread

    def publish(self, evidence: placement.HostEvidence) -> None:
        self.worker.publish(evidence, self.worker.clock.monotonic())

    def close(self) -> None:
        self.worker.close()


@dataclass(frozen=True)
class DurableRecordEncoding:
    value: object
    encoded: str
    key: str


def durable_copy(value: object) -> object:
    """Retain a comparison value even when a nested record can change."""
    if is_dataclass(value) and not isinstance(value, type):
        return replace(value, **{member.name: durable_copy(cast(object, getattr(value, member.name)))
                                  for member in fields(value) if member.init})
    if isinstance(value, Mapping):
        return {key: durable_copy(item) for key, item in cast(Mapping[str, object], value).items()}
    if isinstance(value, tuple):
        return tuple(durable_copy(item) for item in cast(tuple[object, ...], value))
    if isinstance(value, list):
        return [durable_copy(item) for item in cast(list[object], value)]
    return value


@dataclass(frozen=True)
class PublishedPlacementWait:
    input_event_count: int
    request_digest: bytes
    reply: wire.PlacementWait


@dataclass
class PublishedReplies:
    view: wire.ViewReply
    explain: wire.ExplainReply
    wait_positions: dict[str, int]
    placement_waits: dict[str, PublishedPlacementWait]
    cloud_slots_used: int
    providers: ProviderConfiguration
    # The first reader of a reply makes its text; a reply that nobody reads costs nothing.
    view_bytes: bytes = b""
    explain_bytes: bytes = b""
    mine_bytes: bytes = b""


class SnapshotFile:
    """Write the last state of one published file, at most one time in each interval.

    A state that comes too soon after a write waits, and only the last waiting state is written.
    """

    def __init__(self) -> None:
        self.waiting: Callable[[], None] | None = None
        self.last_write: float = float("-inf")

    def due_at(self, interval: float) -> float:
        return float("inf") if self.waiting is None else self.last_write + interval

    def write(self, now: float) -> None:
        """Write the waiting state, if there is one."""
        write, self.waiting = self.waiting, None
        if write is None:
            return
        self.last_write = now
        try:
            write()
        except OSError:
            # The last complete file stays. It expires without a change of the admission result.
            pass


@dataclass(frozen=True)
class NoConnection:
    pass


NO_CONNECTION = NoConnection()


@dataclass(frozen=True)
class NoRequest:
    pass


@dataclass(frozen=True)
class UnitRun:
    """A live run in the line of its unit."""
    place: wire.RunPlace
    line: status_wire.UnitPlace
    # The run got a grant at some time. --replace takes only a run that never started.
    has_grant: bool
    # The run holds a grant or a machine at this time. withdraw takes a run between two steps too (List 6446).
    works_now: bool


@dataclass(frozen=True)
class NamedRunHasGrant:
    """A run that has the typed name has a grant, so the name takes no waiting run."""


@dataclass(frozen=True)
class NoSubmittedPlacementRequest:
    """No submitted request remains for the assignment's provider evidence."""


@dataclass(frozen=True)
class NoWaitReply:
    pass


NO_WAIT_REPLY = NoWaitReply()


@dataclass(frozen=True)
class SourcesUnchanged:
    pass


@dataclass(frozen=True)
class PendingReload:
    """A producer or a showrunner asked for a reload; it starts after the Ok reaches the caller (List 1066)."""

    connection: Connection | NoConnection
    actor: str
    words: str


@dataclass(frozen=True)
class NoPendingReload:
    pass


RELOAD_ROLES = frozenset({"producer", "showrunner"})
RELOAD_REFUSAL = "only a producer or a showrunner can reload the build queue. Send the reason to your showrunner"


@dataclass(frozen=True)
class SourceMissing:
    pass


@dataclass(frozen=True)
class OwnerWatch:
    owner: wire.Owner


@dataclass(frozen=True)
class ScopeWatch:
    path: Path
    episode: str


@dataclass(frozen=True)
class SocketPeerCredentials:
    pid: int
    uid: int


@dataclass
class Connection:
    socket: socket.socket
    received: bytes = b""
    sending: bytes = b""
    request: wire.Request | NoRequest = NoRequest()
    finished: bool = False
    version: int = 1
    placement_request_digest: bytes | None = None
    parent_gate: status_wire.ParentGateTargets | None = None

    @cached_property
    def credentials(self) -> SocketPeerCredentials:
        data = self.socket.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        pid, uid, _gid = struct.unpack("3i", data)
        return SocketPeerCredentials(pid, uid)


@dataclass(frozen=True)
class ConnectionReadiness:
    """These events belong to one socket registration."""
    connection: Connection
    events: int



@dataclass(frozen=True)
class PendingCoordinatorEvidence:
    requested_at: float


@dataclass(frozen=True)
class DeferredOwnerRequest:
    request: wire.AdmitRequest | wire.LaunchRequest | wire.ServiceEstimateRequest
    connection: Connection
    arrived_monotonic: float


@dataclass(frozen=True)
class ParkedPlacement:
    """A placement request whose reply waits for the next pass."""
    request: wire.PlacementRequest
    connection: Connection


@dataclass(frozen=True)
class AdmissionPassInputs:
    """Keep the local inputs and the queue order that includes held CI waiters."""
    local: records.QueueInputs
    queue_order: list[tuple[Path, records.RankedWaiter]]
    full_order: list[tuple[Path, records.RankedWaiter]]
    ranked_waiters: list[tuple[Path, records.RankedWaiter]]


@dataclass(frozen=True, kw_only=True)
class LocalPlacementPreview:
    inputs: records.QueueInputs
    deferred_owners: set[str]
    starting_owners: set[str]
    waits: dict[str, records.WaitReason]


@dataclass(frozen=True)
class NoContinuationClaim:
    """This waiter has not claimed a continuation slot."""


class WaiterClaimDisposition(Enum):
    RELEASE = auto()
    RETURN = auto()
    TRANSFER = auto()


BeforeLaunchRefusal = placement.PrelaunchRefused | execution_identity.HanaCommandAdmissionRefused
SCALER_SETTLEMENT_REQUESTED = placement.AttemptDeclined("scaler settlement requested")
# A cancelled AWS claim stays current until the provider settlement closes it.
AWS_CANCEL_PENDING = "provider settlement remains pending"
GUEST_SETTLED_WITHOUT_START = placement.PrelaunchRefused(GUEST_SETTLEMENT_REQUESTED.reason)


@dataclass(frozen=True)
class MacBusyRefusal:
    received_at: float


@dataclass(frozen=True)
class NoMacBusyRefusal:
    pass


def _mac_busy_refusal(destination: placement.PlacementDestination,
                      report: placement.TerminalAttemptReport | placement.NoTerminalReport
                      ) -> MacBusyRefusal | NoMacBusyRefusal:
    if (destination.provider == "mac" and isinstance(report, placement.TerminalAttemptReport)
            and isinstance(report.outcome, (placement.PrelaunchRefused, placement.AttemptDeclined,
                                            placement.AttemptCancelled))
            and report.outcome.reason == "busy"):
        return MacBusyRefusal(report.received_at)
    return NoMacBusyRefusal()


def _permission_holder(request: wire.PlacementRequest) -> wire.RunIdentity:
    """The run that holds a machine permission: the step's run, or the one runner process of a step outside a run (L2602).

    A busy-Mac retry of that process keeps the pin. A new process of the same session is another holder.
    """
    run = request.run
    return run if isinstance(run, wire.RunIdentity) else wire.RunIdentity(request.owner.pid, request.owner.start_time)


def _final_mac_busy(destination: placement.PlacementDestination, outcome: placement.AttemptOutcome) -> bool:
    return destination.provider == "mac" and outcome == placement.AttemptCancelled("busy")


# The bare episode line (_write_episode_files): only a new ask moves the run on, so its client asks again soon.
_ASK_AGAIN = "waiting"


def episode_wait_line(request: wire.PlacementRequest, reply: wire.PlacementWait) -> str:
    """Name the kind of a wait for its episode line; "" for a short passing reason, whose line stays as it is.

    A line with a kind promises that the service changes the line when the kind changes, or when the run must ask.
    An expired estimate needs a new ask. The estimate of a fresh test expires after some seconds, so only an ask
    renews it while no queue order holds that test.
    """
    wait = reply.wait
    if isinstance(wait, wire.PlacementResourceWait):
        return f"{_ASK_AGAIN} {wait.resource}"
    if not isinstance(wait, wire.Wait):
        return ""
    cause = wait.reason.cause if isinstance(wait.reason, records.HeadAdmissionStatus) else wait.reason
    fresh = isinstance(request.local, wire.LocalAdmissionContext) and request.local.fresh_test
    held = isinstance(wait.snapshot.decision.order_hold, records.HeldBehindHead)
    if isinstance(cause, records.EstimateExpired) or fresh and not held:
        return _ASK_AGAIN
    if isinstance(cause, records.PASSING_CAUSES):
        return ""
    return f"{_ASK_AGAIN} memory"


def _matches_retained_claim(destination: placement.PlacementDestination, claim: placement.ProviderClaimReference) -> bool:
    from scripts.mac_test.mac_test import scopes_overlap

    return (claim.provider == destination.provider and claim.target == destination.target
            and scopes_overlap(claim.scope, destination.scope, mac=destination.provider == "mac"))




def uses_automatic_gate_targets(request: wire.PlacementRequest) -> bool:
    targets = request.identity.gate_targets
    return (targets is not None and not request.constraints.aws_only.pinned and "local-only" not in request.identity.facts)


def _placement_history_applies(saved: records.SavedPlacementAssignment, request: wire.PlacementRequest) -> bool:
    """Keep a cancelled guest's retry decision with its coordinator after settlement."""
    assignment = saved.assignment
    return (assignment.episode == request.episode
            and (saved.state != placement.ClosedAssignment("cancelled")
                 or not is_mac_linux_guest(assignment.destination)
                 or not isinstance(saved.permission, placement.PermissionConsumed)
                 or assignment.owner == request.owner and assignment.since == request.since))


def _guest_start_observed(saved: records.SavedPlacementAssignment) -> bool:
    return saved.guest_execution_observed or isinstance(saved.confirmed_guest_start, records.ConfirmedGuestStart)


def _ssh_attempt_proved_no_start(saved: records.SavedPlacementAssignment) -> bool:
    report = saved.terminal_report
    return (saved.assignment.destination.provider == "ssh" and not _guest_start_observed(saved)
            and isinstance(report, placement.TerminalAttemptReport)
            and isinstance(report.outcome, BeforeLaunchRefusal))


def _guest_retry_released(saved: records.SavedPlacementAssignment) -> bool:
    report = saved.terminal_report
    return (is_mac_linux_guest(saved.assignment.destination)
            and isinstance(saved.permission, placement.PermissionConsumed)
            and saved.guest_proof_required and not _guest_start_observed(saved)
            and isinstance(saved.retry, placement.RetryAt)
            and isinstance(report, placement.TerminalAttemptReport)
            and report.outcome == placement.PrelaunchRefused(MAC_LINUX_START_UNCONFIRMED))


def _guest_retry_applies(saved: records.SavedPlacementAssignment, request: wire.PlacementRequest) -> bool:
    assignment = saved.assignment
    return (_guest_retry_released(saved) and assignment.episode == request.episode
            and assignment.owner == request.owner and assignment.since == request.since)


@dataclass(frozen=True)
class GuestWaitLimitUnavailable:
    """The configuration has no usable Mac Linux wait limit."""


@dataclass
class GuestCleanupWatch:
    """Track how long an attempt has needed end proof."""

    since: float
    overdue: bool = False
    next_alert_at: float = 0
    alert: Future[bool] | None = None


def _guest_wait_limit() -> int | GuestWaitLimitUnavailable:
    try:
        with conf.report_key_changes():
            return target_config.unreachable_wait_seconds(_provider_configuration().read("build_targets"))
    except (OSError, conf.Unusable):
        return GuestWaitLimitUnavailable()


def _guest_wait_timeout(attempt: str, limit: int | GuestWaitLimitUnavailable) -> str:
    if isinstance(limit, GuestWaitLimitUnavailable):
        return f"The Mac Linux wait limit is unavailable for attempt {attempt}."
    return f"Mac Linux did not confirm the end of attempt {attempt} within {limit} seconds."


@dataclass(frozen=True)
class MacLinuxStateReady:
    root: Path


@dataclass(frozen=True)
class MacLinuxStateUnavailable:
    reason: str


def _holds_consumed_guest_slot(saved: records.SavedPlacementAssignment) -> bool:
    # A consumed guest holds the slot until the service records closure.
    return (isinstance(saved.state, placement.CurrentAssignment)
            and is_mac_linux_guest(saved.assignment.destination)
            and isinstance(saved.permission, placement.PermissionConsumed))


def _guest_slot_name(assignment: placement.PlacementAssignment, request: wire.PlacementRequest | None) -> str:
    """Name the attempt from the matching queue request."""
    if request is None or (assignment.owner, assignment.since) != (request.owner, request.since):
        return f"attempt {assignment.attempt}"
    job = request.identity.job
    step = job.step if isinstance(job, StepJob) else request.identity.step or request.profile.step
    if request.identity.what:
        return request.identity.what
    try:
        step = read_step_names().shown(step)
    except conf.Unusable:
        pass
    project = gate.step_project(request.profile.repo)
    return f"{project}: {step}" if project else step


def _estimate_time(request: wire.PlacementRequest) -> float:
    profile = request.profile
    return profile.sizing.estimated_at if isinstance(profile, records.ProgramProfile) else profile.estimated_at


def _with_estimate_time(request: wire.PlacementRequest, estimated_at: float) -> wire.PlacementRequest:
    profile = request.profile
    if isinstance(profile, records.ProgramProfile):
        return replace(request, profile=replace(profile, sizing=replace(profile.sizing, estimated_at=estimated_at)))
    return replace(request, profile=replace(profile, estimated_at=estimated_at))


def _holds_scaler_slot(saved: records.SavedPlacementAssignment) -> bool:
    return isinstance(saved.state, placement.CurrentAssignment) and saved.assignment.destination.provider == "scaler"


def aws_box_started(request: wire.PlacementRequest, saved: records.SavedPlacementAssignment) -> bool:
    """An AWS box that pushed its own gate log after the launch permission proves the remote start (List 1027).

    The box log moves the published cloud state past "requesting". A progress file older than the
    permission belongs to an earlier run of the same caller folder, so it proves nothing.
    """
    permission = saved.permission
    if (saved.assignment.destination.provider != "scaler" or not isinstance(permission, placement.PermissionConsumed)
            or not isinstance(request.local, wire.LocalAdmissionContext) or not request.local.sidecar):
        return False
    current = cloud_progress.read(Path(request.local.sidecar))
    return (isinstance(current, cloud_progress.CloudProgress) and current.state != "requesting"
            and current.updated_at >= permission.consumed_at)


@dataclass
class WaitingAdmission:
    request: wire.AdmitRequest | wire.LaunchRequest
    row: records.Waiter
    connection: Connection | NoConnection
    last_reply: wire.Wait | NoWaitReply = NoWaitReply()
    last_sent: float = float("-inf")
    continuation_claim: records.ContinuationSlot | NoContinuationClaim = NoContinuationClaim()
    landing: LandingTest | OrdinaryTest = ORDINARY_TEST
    cargo_folder: placement.CargoFolder | placement.NoCargoFolder = placement.NoCargoFolder()


def canonical_cargo_folder(folder: placement.CargoFolder) -> placement.CargoFolder:
    try:
        try:
            path = folder.path.resolve(strict=True)
        except FileNotFoundError:
            # Cargo can create the folder after admission.
            path = folder.path.resolve()
        return placement.CargoFolder(path)
    except (OSError, RuntimeError, ValueError) as error:
        raise ValueError(f"cannot resolve the Cargo folder: {error}") from error


def requested_cargo_folder(request: wire.AdmitRequest | wire.LaunchRequest
                           ) -> placement.CargoFolder | placement.NoCargoFolder:
    if isinstance(request, wire.AdmitRequest) and isinstance(request.place, wire.LocalPlace):
        boundary = request.argv.index("--") if "--" in request.argv else len(request.argv)
        output = Path(cargo_target_config.cargo_path_argument(list(request.argv[:boundary]), "--target-dir"))
        if output.is_absolute():
            return canonical_cargo_folder(placement.CargoFolder(output))
    return placement.NoCargoFolder()


def wait_positions(reading: records.QueueRead) -> dict[str, int]:
    floor_waits = gate.gpu_floor_waits(reading)
    positions: dict[str, int] = {}
    position = 0
    for _, row in reading.ordered:
        in_line = (row["pid"], row["since"]) not in floor_waits
        position += int(in_line)
        positions[records.waiter_owner(row)] = position if in_line else 0
    return positions


def without_owners(inputs: records.QueueInputs, owners: set[str]) -> records.QueueInputs:
    """Remove held waiters from the order that the admission pass may start."""
    if not owners:
        return inputs
    return replace(inputs, ordered=[(path, row) for path, row in inputs.ordered if records.waiter_owner(row) not in owners])


def with_guest_claim_returns(inputs: records.QueueInputs, ordered: list[tuple[Path, records.RankedWaiter]],
                             deferred: set[str], policy: records.AdmissionPolicy
                             ) -> tuple[records.QueueInputs, frozenset[str]]:
    """Use only earlier local contenders to return legacy claims from guest waits."""
    if not deferred or not inputs.ordered:
        return inputs, frozenset()
    ordered_owners = inputs.ordered_owners()
    claims = {slot.owner: slot.slot for slot in inputs.slots
              if isinstance(slot, records.ContinuationSlot) and slot.owner in deferred
              and slot.owner not in ordered_owners and isinstance(slot.slot.lifetime, records.TimedHold)}
    if not claims:
        return inputs, frozenset()

    positions = {records.waiter_owner(row): index for index, (_, row) in enumerate(ordered)}
    local_rows = gate.ranked_queue_waiters(inputs)
    guest_waits = [(path, row) for path, row in ordered if records.waiter_owner(row) in claims]
    # Check the guest claims after the local walk so guest waits cannot block local contenders.
    room = gate.inputs_room(inputs, policy)
    kept, used = (room.kept, room.used) if isinstance(room, records.MemoryRoom) else (0, 0)
    decisions = gate.admission_walk(inputs, local_rows + guest_waits, room, inputs.now, policy,
                                   kept, used, policy.safety_bytes, gate.start_spacing_after(inputs.now, policy))
    returned: set[str] = set()
    for entry in decisions[len(local_rows):]:
        hold = entry.decision.order_hold
        if isinstance(hold, records.HeldBehindHead):
            head = records.waiter_owner(hold.waiter)
            owner = records.waiter_owner(entry.waiter)
            # Use the original order to check that the local contender is earlier than the guest wait.
            if head in ordered_owners and positions[head] < positions[owner]:
                returned.add(claims[owner].reservation)
    if returned:
        inputs = replace(inputs, slots=gate.return_slot_claims(inputs.slots, returned))
    return inputs, frozenset(returned)


@dataclass(frozen=True)
class NoPass:
    pass


def _no_fault(_stage: str) -> None:
    pass


def _place_key(owner: wire.Owner | placement.SubmittingOwner, since: float) -> str:
    return f"{records.run_owner(owner.pid, owner.start_time)}:{since:.17g}"


@dataclass(frozen=True)
class RunStep:
    """One step of a run, as rule 20 counts it."""
    key: str
    # The step runs test binaries (records.TEST_BINARY_STEPS).
    tests: bool


def _run_step(owner: wire.Owner | placement.SubmittingOwner, since: float, step: str, scope: str) -> RunStep:
    """Name one step of a run: verify.sh sends every step with one owner and one arrival time.

    The local grant and the Mac start of one step give the same name, so a step that moves counts once.
    """
    return RunStep("\t".join((_place_key(owner, since), step, scope)), step in records.TEST_BINARY_STEPS)


def _local_step(record: ReservationRecord) -> RunStep:
    return _run_step(record.owner, record.queue_waiter["since"], record.step, record.test_scope)


def _placed_step(request: wire.PlacementRequest) -> RunStep:
    profile = request.profile
    scope = profile.scope if isinstance(profile, records.StepProfile) else "full"
    return _run_step(request.owner, request.since, profile.step, scope)


def _refreshes(first: wire.Request | NoRequest, request: wire.Request) -> bool:
    """A new estimate for the same episode keeps its connection, so the waiter keeps its place."""
    same_kind = ((isinstance(first, wire.AdmitRequest) and isinstance(request, wire.AdmitRequest))
                 or (isinstance(first, wire.LaunchRequest) and isinstance(request, wire.LaunchRequest))
                 or (isinstance(first, wire.ServiceEstimateRequest) and isinstance(request, wire.ServiceEstimateRequest)))
    return (same_kind and isinstance(first, (wire.AdmitRequest, wire.LaunchRequest, wire.ServiceEstimateRequest))
            and isinstance(request, (wire.AdmitRequest, wire.LaunchRequest, wire.ServiceEstimateRequest))
            and (request.episode, request.owner, request.since) == (first.episode, first.owner, first.since))


# systemd passes the first inherited socket at this descriptor.
LISTEN_FD = 3
# A drop beside a row that left finds its place in a line at most this many revisions old (List 944).
SEEN_MOVE_LINES = 32
ADMISSION_SOURCE_RELOAD = "BUILD_ADMISSION_SOURCE_RELOAD"


def _notify(message: str) -> None:
    address = os.environ.get("NOTIFY_SOCKET", "")
    if address:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notifier:
            notifier.connect("\0" + address[1:] if address.startswith("@") else address)
            _ = notifier.send(message.encode())


def finalization_outcome(ending: ReservationEnding
                         ) -> tuple[step_estimator.FinalOutcome, int | step_estimator.OutcomeNotRecorded,
                                    gate.StepEnd | gate.TokenReturn | gate.HandOff]:
    if isinstance(ending, TokenWaiting):
        return step_estimator.Completed(), 0, gate.TokenReturn()
    if isinstance(ending, FirstStepHandOff):
        # The step goes on under the command's own admission.
        return step_estimator.HandedOff(), gate.OUTCOME_NOT_RECORDED, gate.HandOff()
    if isinstance(ending, ReleaseStatus):
        return (step_estimator.Completed() if ending.status == 0 else
                step_estimator.Killed() if ending.status >= 128 else step_estimator.Failed()), ending.status, gate.StepEnd()
    return step_estimator.OwnerGone(), gate.OUTCOME_NOT_RECORDED, gate.StepEnd()


@dataclass(frozen=True)
class ServiceStateWrites:
    """Validate the service directory and each mutation target before publication."""
    directory: Path

    def require(self, *paths: Path) -> None:
        targets = paths or (self.directory, self.directory / "state.json",
                            self.directory / "queue.json", self.directory / "progress_profiles")
        override_guard.require_shared_state_write(
            Path(__file__), "build_queue/admission_service.py", *targets)

    def register(self, record: ReservationRecord) -> None:
        """Check each saved or new reservation before it enters service state."""
        path = Path(record.path)
        targets = [path, path.with_suffix(".max"), path.with_suffix(".wave"),
                   path.parent / "anon_peaks.jsonl", path.parent / "queue_times.jsonl"]
        if record.sidecar:
            sidecar = Path(record.sidecar)
            targets.extend((sidecar, progress.progress_path(sidecar, "json"), progress.progress_path(sidecar, "log"),
                            remote_use.use_path(sidecar), Path(str(sidecar) + ".cloud.json")))
        self.require(*targets)


@dataclass(frozen=True)
class RegisteredServiceWrites:
    """The service checked its reservations when they entered state."""
    writes: ServiceStateWrites


class StateIntents:
    """Persist finalization before history; remove the entry only after history.

    clear changes memory only. The caller's next save writes the removal; a stop before it
    finishes the entry again from its saved intent.
    """
    def __init__(self, reservations: dict[str, ReservationRecord],
                 advance_generation: Callable[[], None], episode: str,
                 persist: Callable[[], None], fault: Callable[[str], None],
                 places: dict[str, WaiterPlace], writes: ServiceStateWrites | RegisteredServiceWrites, *,
                 retire_verify_grant: Callable[[ReservationRecord], None] | None = None,
                 forget_lost_move: Callable[[str], None] | None = None) -> None:
        boundary = writes.writes if isinstance(writes, RegisteredServiceWrites) else writes
        selected = (reservations[episode],) if isinstance(writes, RegisteredServiceWrites) else reservations.values()
        boundary.require(*(Path(record.path) for record in selected),
                         *(Path(record.sidecar) for record in selected if record.sidecar))
        self.writes: ServiceStateWrites = boundary
        self.reservations: dict[str, ReservationRecord] = reservations
        self.places: dict[str, WaiterPlace] = places
        self.advance_generation: Callable[[], None] = advance_generation
        self.episode: str = episode
        self.persist: Callable[[], None] = persist
        self.fault: Callable[[str], None] = fault
        self.retire_verify_grant: Callable[[ReservationRecord], None] | None = retire_verify_grant
        self.forget_lost_move: Callable[[str], None] | None = forget_lost_move

    def _require_record(self) -> None:
        record = self.reservations[self.episode]
        paths = (Path(record.path), Path(record.sidecar)) if record.sidecar else (Path(record.path),)
        self.writes.require(*paths)

    def save(self, row: records.Reservation, intent: records.FinalizationIntent) -> None:
        self._require_record()
        record = self.reservations[self.episode]
        if record.reservation_id != row.get("reservation_id"):
            raise ValueError("finalization reservation changed")
        self.reservations[self.episode] = replace(record, finalization=intent)
        self.persist()
        self.fault("after_finalization_intent")

    def published(self, row: records.Reservation) -> None:
        self._require_record()
        if row["step"] == "build":
            self.advance_generation()

    def clear(self, row: records.Reservation) -> None:
        self._require_record()
        if self.reservations[self.episode].reservation_id != row.get("reservation_id"):
            raise ValueError("finalization reservation changed")
        self.fault("after_history_append")
        record = self.reservations[self.episode]
        key = _place_key(record.owner, record.queue_waiter["since"])
        place = self.places.get(key)
        # A placement release can precede a refusal before launch.
        awaiting_report = (isinstance(record.ending, CallerRelease) and place is not None
                           and place.episode == self.episode and bool(place.move_id))
        if not isinstance(record.ending, TokenWaiting) and not awaiting_report:
            _ = self.places.pop(key, None)
            if place is not None and isinstance(place.lost_launch_at, float) and self.forget_lost_move is not None:
                self.forget_lost_move(place.move_id)
        del self.reservations[self.episode]
        if self.retire_verify_grant is not None:
            self.retire_verify_grant(record)


@dataclass(frozen=True)
class ServiceEstimatedAdmission(wire.AdmitRequest):
    """Keep the runner separate from the unit of the run."""
    runner: str = field(kw_only=True)
    job_start: records.CiJobStart = field(default=records.NO_JOB_START, kw_only=True)
    github_run: records.CiGitHubRun = field(default=records.GITHUB_RUN_NOT_RECORDED, kw_only=True)


def wait_line_name(waiting: WaitingAdmission) -> str:
    """Name a queued build from its recorded owner and step."""
    return row_line_name(waiting.row)


def row_line_name(row: records.Waiter) -> str:
    """Name a queued build from its waiter row."""
    what = codec.row_what(row.get("what", ""), row.get("step", ""))
    return codec.wait_line_name(row.get("unit", ""), row.get("session_name", ""), row.get("folder", ""), what)


type StepCandidates = Callable[[wire.PlacementRequest, str], tuple[placement.PlacementCandidate, ...] | str]
type GateRequestMaker = Callable[[wire.PlacementRequest], wire.PlacementRequest | str]


def _macos_exclusion(request: wire.PlacementRequest, target: str) -> placement.FixedExclusion | None:
    if target == "cargo-aws" and "macos" in request.identity.facts:
        return placement.FixedExclusion("macOS tests run on the Mac")
    return None


def _configured_candidates(request: wire.PlacementRequest, pin: str, readers: RepositoryReaders | None = None
                           ) -> tuple[placement.PlacementCandidate, ...] | str:
    """The step's candidates from the queue's own configuration, or why the queue cannot read them (List 2760).

    pin names the one machine that the step is pinned to, or is empty. A local route keeps the step's local reason.
    The service passes its saved repository identities, so a request starts no Git process.
    """
    from scripts.build_targets import build_targets
    from scripts.direct import step_selection

    constraints, route = request.constraints, request.route
    kind = constraints.command_kind
    if isinstance(kind, placement.CommandKindNotSent):
        return "the request sends no command kind"
    routing = (route if isinstance(route, target_config.LocalRequired) and route != target_config.WRITES_TREE
               else target_config.ANY_ELIGIBLE_TARGET)
    try:
        gpu = target_config.gpu_test_targets(conf.read("build_targets")) if "gpu" in request.identity.facts else ()
        built = build_targets.fixed_placement_constraints(Path(constraints.repository), constraints.package, kind,
            constraints.command, constraints.session, constraints.source_key, routing,
            step_selection.Pinned(pin) if pin else step_selection.ROUTED,
            writes_tree=named_machines.writes_tree(request), gpu_test_targets=gpu,
            readers=readers if readers is not None else build_targets.GIT_REPOSITORY_READERS)
    except (OSError, conf.Unusable, target_config.ConfigError, ValueError) as error:
        return str(error)
    if gpu and not built.candidates:
        return "no configured candidate matches gpu_test_targets"
    # Keep the candidate so a producer pin receives the reason for the refusal when no Mac is registered.
    return tuple(replace(candidate, eligibility=exclusion)
                 if (exclusion := _macos_exclusion(request, candidate.destination.target)) else candidate
                 for candidate in built.candidates)


def _configured_gate_request(request: wire.PlacementRequest) -> wire.PlacementRequest | str:
    from scripts.build_targets.gate_targets import queue_gate_request

    return queue_gate_request(request)


def _member_producer(member_id: str) -> staff.StaffRow | None:
    """The producer of a staff row's production: the producer map row or the producer on its owner chain (List 2760)."""
    from scripts.production import producer_map

    found = producer_map.producer_for(staff.StaffId(member_id), staff.local_snapshot())
    return found.producer if isinstance(found, producer_map.MappedProducer) else None


def _staff_member(reference: str) -> staff.StaffRow | None:
    """The staff row that a staff id, a current session id or one exact name gives (List 2602)."""
    row = staff.local_snapshot().resolve_member_reference(reference)
    return row if isinstance(row, staff.StaffRow) else None


@cache
def loaded_git_revision(source_root: Path) -> str:
    """Read the source revision once per process."""
    try:
        return subprocess.check_output(["git", "-C", str(source_root), "rev-parse", "--verify", "HEAD"],
                                       stderr=subprocess.DEVNULL, text=True, timeout=2).strip()
    except (OSError, subprocess.SubprocessError):
        return "unavailable"


def peer_uid(connection: Connection | NoConnection) -> int:
    """Read the account before any replay or state lookup."""
    if isinstance(connection, NoConnection):
        return os.getuid()
    return connection.credentials.uid


def permission_key(member_id: str, machine: str, named_id: str = "") -> str:
    """The key of a machine permission: the unit and the machine (L2602 part b), then the worker that it names (List 6007)."""
    key = f"{member_id}\t{machine}"
    return key if named_id in ("", member_id) else f"{key}\t{named_id}"


def _permission_owner(permission: wire.MachinePermission) -> wire.RunIdentity | wire.NoRun:
    """The run that took the permission, or else the run that it pinned, or NO_RUN. That run can have ended."""
    return permission.run if isinstance(permission.run, wire.RunIdentity) else permission.pinned


def permission_covers(permission: wire.MachinePermission, member_id: str, staff_id: str) -> bool:
    """True when the permission covers the caller: a worker's permission does not change the runs of the other workers (L3152)."""
    return bool(member_id) and permission.member_id == member_id and permission.named_id in ("", member_id, staff_id)


def _step_name(constraints: placement.PlacementConstraints) -> str:
    """The step name that a later step fact reads: the command words decide a lint step, not the caller's kind (producer 15:01, point 5)."""
    if target_config.command_is_lint(constraints.command):
        return "lint"
    kind = constraints.command_kind
    return kind if isinstance(kind, str) and kind != "lint" else ""


def _peer_pid(connection: Connection) -> int:
    """The kernel's pid of the peer process; a caller cannot change it."""
    return struct.unpack("3i", connection.socket.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]


def process_uid(pid: int, proc: Path) -> int | OwnerProcessGone | OwnerProcessUnreadable:
    try:
        for line in read_proc_text(proc / str(pid) / "status").splitlines():
            if line.startswith("Uid:"):
                return int(line.split()[1])
    except (FileNotFoundError, ProcessLookupError):
        return OwnerProcessGone()
    except (OSError, ValueError, IndexError) as error:
        return OwnerProcessUnreadable(str(error))
    return OwnerProcessUnreadable("the process status has no UID")


def episode_constraints(first: placement.PlacementConstraints,
                        later: placement.PlacementConstraints) -> placement.PlacementConstraints:
    """Keep the constraints of an episode's first request, so a later land or a busy target cannot change them.

    A request from an older client has no command kind. A newer client of the same episode adds it.
    """
    if isinstance(first.command_kind, placement.CommandKindNotSent):
        return replace(first, command_kind=later.command_kind)
    return first


class AdmissionServer:
    def __init__(self, state_dir: Path, clock: Clock, readings: Readings, proc: Proc, *,
                 fault: Callable[[str], None] = _no_fault, socket_path: Path | None = None,
                 capture_root: Path = CARGO_CAPTURE_ROOT,
                 host_probe: Callable[[placement.HostEvidenceKey], placement.HostEvidence] | None = None,
                 trace_policy: memory_trace.MemoryTracePolicy | memory_trace.TracesOff = memory_trace.TRACES_DISABLED,
                 job_start_reader: Callable[[wire.Owner], records.CiJobStart] | None = None,
                 scaler_reader: ScalerReader | None = None,
                 caller_role: Callable[[int], named_machines.CallerRole] | None = None,
                 member_row: Callable[[str], staff.StaffRow | None] | None = None,
                 member_producer: Callable[[str], staff.StaffRow | None] | None = None,
                 step_candidates: StepCandidates | None = None, gate_request: GateRequestMaker | None = None) -> None:
        state_dir = state_dir.resolve()
        self.writes: ServiceStateWrites = ServiceStateWrites(state_dir)
        self.writes.require()
        self.state_dir: Path = state_dir
        self.clock: Clock = clock
        self.readings: Readings = readings
        self.proc: Proc = proc
        # An older CI front sends no job start, so the service reads it from the runner process.
        self.job_start_reader: Callable[[wire.Owner], records.CiJobStart] = (job_start_reader if job_start_reader is not None
            else lambda owner: ci_job_start.read_queue_job_start(owner.pid, owner.start_time, proc.path))
        self.fault: Callable[[str], None] = fault
        # List 845: a request that names machines needs a producer session on the peer's process chain.
        self.caller_role: Callable[[int], named_machines.CallerRole] = (caller_role if caller_role is not None
            else lambda pid: named_machines.local_caller_role(pid, proc.path))
        # List 2602: the staff row that a producer names to hold a machine permission.
        self.member_row: Callable[[str], staff.StaffRow | None] = (member_row if member_row is not None
            else _staff_member)
        # List 2760: the producer that a staff row's machine ask goes to.
        self.member_producer: Callable[[str], staff.StaffRow | None] = (member_producer if member_producer is not None
            else _member_producer)
        # List 2760: the queue builds each step's candidates and each gate's targets from its own configuration.
        # Placement reads each checkout's repository identities through this map, not from Git at each pass.
        self.repository_identities: RepositoryIdentities = RepositoryIdentities()
        self.step_candidates: StepCandidates = (step_candidates if step_candidates is not None
                                                else partial(_configured_candidates, readers=self.repository_identities))
        self.gate_request: GateRequestMaker = gate_request if gate_request is not None else _configured_gate_request
        self.socket_path: Path = socket_path if socket_path is not None else wire.admission_socket_path()
        self.waiters: dict[str, WaitingAdmission] = {}
        self.verify_run_slots: dict[str, VerifyRunSlot] = {}
        # List 6096: whether the user started each waiting command, by owner.
        self.user_command: Callable[[wire.Owner], bool] = lambda owner: named_machines.user_command(
            owner.pid, owner.start_time, proc=proc.path, sessions=sessions_directory())
        self.user_commands: dict[str, bool] = {}
        self.remote_verify_slots: dict[str, str | RemoteVerifyLineage] = {}
        self.pending_cloud_groups: dict[str, PendingCloudGroup] = {}
        self.queue_pins: QueuePins = ()
        self.move_revision: QueueMoveRevision = QueueMoveRevision(records.QueueMoveLine(uuid.uuid4().hex, ()))
        # Recent revisions: a drop beside a row that left uses the line the page saw (List 944).
        self.previous_move_revisions: deque[QueueMoveRevision] = deque(maxlen=SEEN_MOVE_LINES)
        self.reservations: dict[str, ReservationRecord] = {}
        self.lifecycle_outbox: tuple[PendingAdmission | PendingLeft, ...] = ()
        self.places: dict[str, WaiterPlace] = {}
        self.lost_move_ids: set[str] = set()
        self.run_places: dict[str, wire.RunPlace] = {}
        self.held_places: tuple[records.HeldPlace, ...] = ()
        self.build_history_generation: int = 0
        self.ledger: ReplayLedger = ReplayLedger({})
        self.placement_replacements: ReplayLedger = ReplayLedger({})
        self.placement_requests: dict[str, wire.PlacementRequest] = {}
        self.placement_request_digests: dict[str, str] = {}
        self.placement_received_at: dict[str, float] = {}
        # When each waiting placement's client last asked in this load; _stopped_clients covers the loaded requests.
        self.placement_heard_at: dict[str, float] = {}
        self.heard_from_start: float = self.clock.now()
        self.input_event_count: int = 0
        self.pending_coordinators: dict[placement.SubmittingOwner, PendingCoordinatorEvidence] = {}
        self.assignments: dict[str, records.SavedPlacementAssignment] = {}
        self.current_assignments: dict[str, str] = {}
        # The line last written to admission/episodes/<episode>; None until the first persist reads the folder.
        self.episode_lines: dict[str, str] | None = None
        # The line that the last pass gave each episode; "" keeps the line of a wait as it is.
        self.episode_waits: dict[str, str] = {}
        self.mac_outages: dict[str, MacOutageFence] = {}
        self.mac_linux_state: MacLinuxStateReady | MacLinuxStateUnavailable = MacLinuxStateUnavailable(
            "The Mac Linux state root setup has not run.")
        self.manual_guest_settlement: set[str] = set()
        self.guest_cleanup_watches: dict[str, GuestCleanupWatch] = {}
        self.guest_reconcile_starts: dict[str, float] = {}
        self.pending_guest_cleanup_actions: set[str] = set()
        self.guest_cleanup_action_jobs: dict[str, Future[bool]] = {}
        self.mac_linux_read_deadlines: dict[tuple[str, placement.PlacementDestination], float] = {}
        self.execution_evidence: dict[str, execution_identity.ExecutionEvidence] = {}
        self.prerequisites: dict[str, placement.LocalExecutionPrerequisite] = {}
        self.placement_eligibility: dict[str, tuple[placement.CandidateEligibility, ...]] = {}
        self.placement_run_limited: set[str] = set()
        self.placement_candidate_waits: dict[str, dict[placement.PlacementDestination, PlacementCandidateWait]] = {}
        self.local_hold_holders: dict[str, placement.ResourceHolder] = {}
        self.provider_hold_holders: dict[str, dict[placement.PlacementDestination, placement.ResourceHolder]] = {}
        self.host_probe: Callable[[placement.HostEvidenceKey], placement.HostEvidence] = (
            host_probe if host_probe is not None else self._read_host_evidence)
        self.host_readers: dict[placement.HostEvidenceKey, HostEvidenceReader] = {}
        self.mac_busy_expedited_at: dict[placement.HostEvidenceKey, float] = {}
        self.host_targets: dict[tuple[str, str], HostEvidenceWorker] = {}
        self.mac_recovery_lock: threading.Lock = threading.Lock()
        self.mac_recovery_retry_at: dict[str, float] = {}
        self.mac_berth_pending_file: Path = state_dir / MAC_BERTH_PENDING_FILE
        self.mac_berth_return: MacInstallHold | None = self._read_mac_install_hold()
        self.mac_berth_install: MacBerthInstall | None = None
        # A failed install starts again only after a change: new main inputs, a Mac return or a service start (L5639).
        self.mac_berth_stopped_inputs: MacBerthInputs | None = None
        self.mac_berth_outage_at: float | None = None
        self.mac_off_watches: dict[str, MacOffWatch] = {}
        self.mac_disk_recoveries: dict[str, MacDiskRecovery] = {}
        self.mac_disk_shortages: dict[str, MacDiskShortage] = {}
        self.mac_disk_retry_at: dict[str, float] = {}
        self.background_local_evidence: bool = host_probe is None
        self.host_observations: dict[placement.HostEvidenceKey, placement.HostEvidence] = {}
        self.scaler_readings: dict[tuple[str, SuiteMode, type[DailyLimitScope], GatePin], ScalerReading] = {}
        self.scaler_reader: ScalerReader = scaler_reader if scaler_reader is not None else InProcessScalerReader()
        # The newest finished AWS spending check, and the check that runs, for each daily limit scope and kind of run.
        self.aws_spending: dict[tuple[type[DailyLimitScope], placement.SpendingRun], SpendingAnswer] = {}
        self.aws_spending_check: dict[tuple[type[DailyLimitScope], placement.SpendingRun], SpendingAnswer] = {}
        self.host_requests: dict[placement.HostEvidenceKey, wire.PlacementRequest] = {}
        self.placement_host_keys: dict[tuple[str, placement.PlacementDestination], placement.HostEvidenceKey] = {}
        self.settlement_host_keys: dict[str, placement.HostEvidenceKey] = {}
        # Start time of each hold that keeps a remote destination for an older waiting request.
        self.placement_holds: dict[tuple[str, placement.PlacementDestination], float] = {}
        # The reading that answered each ended hold. That reading never starts another hold.
        self.placement_hold_answers: dict[tuple[str, placement.PlacementDestination], float] = {}
        self.spacing: records.StartSpacing = records.ReadyToStart()
        self.last_inputs: records.QueueInputs | NoPass = NoPass()
        self.last_result: gate.PassResult | NoPass = NoPass()
        self.last_policy: records.AdmissionPolicy | NoPass = NoPass()
        self.last_cloud_waiters: tuple[WaitingAdmission, ...] = ()
        # The natedev hold of each held local waiter at the last pass.
        self.local_holds: dict[str, records.HomeHeld | records.ReadingUnavailable] = {}
        self.alerts: AdmissionAlertSender = AdmissionAlertSender()
        self.source_alert_jobs: list[SourceAlertJob] = []
        self.reading_hold: UnreadableReadingHold | NoReadingHold = NoReadingHold()
        self.reading_alert_delivery: ReadingAlertDelivery | NoReadingAlertDelivery = NoReadingAlertDelivery()
        self.capture_launch_gate: command_capture.CaptureLaunchGate = command_capture.CaptureLaunchGate()
        self.closing: threading.Event = self.capture_launch_gate.closed
        self.reading_alert_send: AdmissionAlertSend = AdmissionAlertSend(self.capture_launch_gate)
        self.settlement_alert_send: AdmissionAlertSend = AdmissionAlertSend(self.capture_launch_gate)
        self.source_alert_send: AdmissionAlertSend = AdmissionAlertSend(self.capture_launch_gate)
        self.no_client_alert_send: AdmissionAlertSend = AdmissionAlertSend(self.capture_launch_gate)
        # List 2602: the producer hears when a pinned run stops at the permission's end.
        self.pin_end_alert_send: AdmissionAlertSend = AdmissionAlertSend(self.capture_launch_gate)
        self.mac_return_alert_send: AdmissionAlertSend = AdmissionAlertSend(self.capture_launch_gate)
        # The notices sent for runs whose clients are still stopped; send.py keeps each key across restarts.
        self.no_client_notices: set[str] = set()
        self.reading_alert_needs_clear: bool = True
        self.outage_alert_needs_clear: bool = True
        self.listener_started_at: float = float("inf")
        self.configuration: gate.UsableAdmissionConfiguration | gate.UnusableAdmissionConfiguration = gate.UnusableAdmissionConfiguration("configuration not read")
        self.last_usable_configuration: records.MemoryConfig | NoPass = NoPass()
        self.request_slow_seconds: float = float("inf")
        # Started at the first request that a finite slow limit times; it names where a slow request spends its time.
        self.stack_sampler: stack_sampler.StackSampler | None = None
        self.caller_versions: dict[str, str] = {}
        self.slots: dict[str, records.RunSlot] = {}
        self.ended_step_plans: dict[str, wire.RunIdentity] = {}
        # List 2602: producer permissions to name machines, by the staff id that holds each one.
        self.machine_permissions: dict[str, wire.MachinePermission] = {}
        # L2602 part a: the member whose permission pinned each episode, until the episode's assignment takes it.
        self.pinned_episodes: dict[str, str] = {}
        # List 2602: the completed steps of each live run, which prove a step fact.
        self.run_steps: dict[str, wire.RunSteps] = {}
        self.progress_history: progress.ProfileHistory = progress.ProfileHistory(state_dir / "progress_profiles")
        self.progress_captures: progress.CaptureReader = progress.CaptureReader(capture_root)
        try:
            self.boot_id: str = boot_identity(proc.path)
        except (OSError, ValueError):
            self.boot_id = ""
        self.host: str = store.host_name()
        self.watch_mac_return: bool = host_probe is None
        self.pass_stale: bool = False
        self.pending_configuration: gate.UsableAdmissionConfiguration | gate.UnusableAdmissionConfiguration | NoPass = NoPass()
        self.moves: approved_moves.MoveProgress = approved_moves.MoveProgress()
        self.last_diagnostics: tuple[records.ConfigurationDiagnostic, ...] = ()
        self._pending_replies: dict[str, list[wire.Reply]] = {}
        self.state_write_lock: threading.Lock = threading.Lock()
        self._persisted: str = ""
        self._persisted_state_prefix: str = ""
        self._guest_reconcile_starts_pending: bool = False
        self.durable_encodings: dict[tuple[str, str], DurableRecordEncoding] = {}
        # Each replay ledger keeps the encoding of each entry, so a new reply encodes one entry, not the whole ledger.
        self.replay_entry_encodings: dict[str, dict[str, tuple[ReplayEntry, str]]] = {}
        self.published: PublishedReplies | NoPass = NoPass()
        self.counter_samples: SampleReader[progress.ProgressCounter | progress.NoCounter] = SampleReader(
            lambda sidecar: progress.progress_path(sidecar, "json"), progress.read_counter)
        self.use_samples: SampleReader[remote_use.RemoteUse | remote_use.NoRemoteUse] = SampleReader(
            remote_use.use_path, remote_use.read)
        self.view_file: SnapshotFile = SnapshotFile()
        self.queue_file: SnapshotFile = SnapshotFile()
        self.system_reader: SystemReader | NoSystemReader = NoSystemReader()
        self.trace_policy: memory_trace.MemoryTracePolicy | memory_trace.TracesOff = trace_policy
        self.system_evidence: SystemEvidence | NoPass = NoPass()
        self.owner_confirmation_reading: object = object()
        self.owner_confirmations: dict[int, OwnerStartReading] = {}
        self.reader_requested: bool = False
        self.deferred_requests: list[DeferredOwnerRequest] = []
        self.parked_placements: list[ParkedPlacement] = []
        # Placement requests read in the loop drain wait until every ready query has its answer.
        self.drained_placements: list[ParkedPlacement] = []
        self.park_placements: bool = False
        self.last_pass_started: float = float("-inf")
        self.receiving_requests: bool = False
        self.connections: dict[int, Connection] = {}
        self.watchers: dict[int, OwnerWatch | ScopeWatch] = {}
        self.epoll: select.epoll = select.epoll()
        self.alert_events: int = os.eventfd(0, os.EFD_NONBLOCK | os.EFD_CLOEXEC)
        self.epoll.register(self.alert_events, select.EPOLLIN)
        self.reading_events: int = os.eventfd(0, os.EFD_NONBLOCK | os.EFD_CLOEXEC)
        self.epoll.register(self.reading_events, select.EPOLLIN)
        self.listener: socket.socket | NoConnection = NoConnection()
        self.inherited_listener: bool = False
        # A source change under systemd runs the new code in this process and keeps the socket.
        self.replace_in_place: bool = False
        self.pending_reload: PendingReload | NoPendingReload = NoPendingReload()
        # The journal line names the cause of each reload in place.
        self.reload_cause: str = ""
        self.stopped: bool = False
        self.closed: bool = False
        self.next_pass: float = float("inf")
        # A timer pass is due only by the clock. While the reader reads at the pass interval, its reading runs the pass instead.
        self.timer_pass: bool = False
        self.timer_interval: float = 0.0
        self.reader_waiting: bool = False
        self.next_progress_sweep: float = float("-inf")
        self.next_source_check: float = float("inf")
        # The service watches each loaded module under this folder and stops when one changes.
        self.source_root: Path = Path(__file__).resolve().parents[1]
        self.source_module_count: int = len(sys.modules)
        self.sources: dict[Path, tuple[int, int] | SourceMissing] = {
            path: self._stamp(path) for path in self._source_paths()}
        self.source_change_at: float | SourcesUnchanged = SourcesUnchanged()
        self.changed_sources: set[Path] = set()
        state_dir.mkdir(parents=True, exist_ok=True)

        self.config_path: Path = conf.path("build_admission")
        self.config_events: int = inotify.open_watch()
        self.config_watch: int = -1
        self.config_parent: Path = self.config_path.parent
        self.config_parent_identity: tuple[int, int] = (-1, -1)
        self.config_event_names: frozenset[str] = frozenset()
        # A watch event marks the configuration for a read at the next pass, even when another reader drains the event.
        self.configuration_stale: bool = True
        # The last read, also when a request read it and no pass used it yet.
        self.latest_read_configuration: gate.UsableAdmissionConfiguration | gate.UnusableAdmissionConfiguration | NoPass = NoPass()
        self.next_config_watch_retry: float = float("inf")
        self._arm_config_watch()
        self.epoll.register(self.config_events, select.EPOLLIN)

        self._observe_mac_switch()
        self._restore()
        self._remove_unheld_aws_gate_files()
        _ = self.run_pass()

    def _restore(self) -> None:
        path = self.state_dir / "state.json"
        if path.exists():
            self._persisted = path.read_text()
            state = parse_service_state(self._persisted, warn_missing_folders=True)
            members = (records.queue_staff() if state.reservations or state.places or state.placement_requests
                       else records.NO_STAFF_LOOKUP)
            for episode, record in state.reservations.items():
                row = record.queue_waiter
                if not row.get("ci_runner"):
                    caller = self._stored_caller(row.get("session_id", ""), row.get("session_name", ""),
                                                 row.get("unit", ""), members=members)
                    record = replace(record, queue_waiter={**row, "session_name": caller.name, "unit": caller.unit})
                    state.reservations[episode] = record
                self.writes.register(record)
            for key, place in state.places.items():
                identity = place.queue_identity
                caller = self._stored_caller(identity["session_id"], identity["session_name"],
                                             identity.get("unit", ""), members=members)
                state.places[key] = replace(place, queue_identity={
                    **identity, "session_name": caller.name, "unit": caller.unit})
                if place.move_id and isinstance(place.lost_launch_at, float):
                    self.lost_move_ids.add(place.move_id)
            self.reservations, self.places = state.reservations, state.places
            self.queue_pins = state.queue_pins
            for key, entry in state.ledger.items():
                if (pending := legacy_source_alert_clear(key, entry)) is not None:
                    self.source_alert_jobs.append(SourceAlertJob(pending))
                else:
                    self.ledger[key] = entry
            self.placement_replacements = ReplayLedger(state.placement_replacements)
            self.spacing = state.spacing
            self.moves = state.moves
            self.build_history_generation = state.build_history_generation
            # A state from before the run numbers has none, so read each live run again.
            self.run_places = {
                key: replace(place, number=process_run_number(place.run.pid, self.proc.path))
                if isinstance(place.number, NoRunNumber) and self._run_alive(place.run) else place
                for key, place in state.run_places.items()}
            self.slots.update((key, slot) for key, slot in state.planned_slots.items() if self._run_alive(slot.run))
            self.ended_step_plans = {key: run for key, run in state.ended_step_plans.items() if self._run_alive(run)}
            # An older state keyed a permission by the unit alone (L2602 part b), or left out the worker that it names.
            keys = {saved: permission_key(permission.member_id, permission.machine, permission.named_id)
                    for saved, permission in state.machine_permissions.items()}
            self.machine_permissions = {keys[saved]: permission for saved, permission in state.machine_permissions.items()
                                        if not isinstance(permission.run, wire.RunIdentity) or self._run_alive(permission.run)}
            self.pinned_episodes = {episode: keys.get(saved, saved) for episode, saved in state.pinned_episodes.items()
                                    if episode in state.placement_requests}
            self.run_steps = {key: steps for key, steps in state.run_steps.items() if self._run_alive(steps.run)}
            self.held_places = state.held_places
            self.verify_run_slots = saved_verify_run_slots(state)
            for pending in state.lifecycle_outbox:
                if isinstance(pending, SourceAlert):
                    message = re.sub(r"(?m)^Given: .*", "Given: not resolved.", pending.message, count=1)
                    self.source_alert_jobs.append(SourceAlertJob(replace(pending, message=message)))
                elif isinstance(pending, SourceAlertClear):
                    self.source_alert_jobs.append(SourceAlertJob(pending))
                else:
                    self.lifecycle_outbox = (*self.lifecycle_outbox, pending)
            self.caller_versions = state.caller_versions
            self.placement_requests = {
                key: replace(request, identity=self._named_identity(self._placement_identity(request), members=members))
                for key, request in state.placement_requests.items()}
            self.placement_request_digests = {episode: digest for episode, digest in state.placement_request_digests.items()
                                              if episode in self.placement_requests}
            # Restored requests require evidence from this service load.
            self.placement_received_at = dict.fromkeys(self.placement_requests, self.clock.now())
            self.assignments = state.assignments
            self.current_assignments = state.current_assignments
            self.remote_verify_slots = state.remote_verify_slots
            for slot in tuple(self.verify_run_slots.values()):
                self._release_unused_verify_slot(slot)
            self.mac_outages = state.mac_outages
            self.mac_off_watches = {name: MacOffWatch(reading) for name, reading in state.mac_off_readings.items()}
            self.pending_guest_cleanup_actions.update(state.pending_guest_cleanup_actions)
            self.guest_reconcile_starts = {key: started for key, started in state.guest_reconcile_starts.items()
                if (saved := self.assignments.get(key)) is not None and _holds_consumed_guest_slot(saved)}
            self.pending_cloud_groups = state.pending_cloud_groups
            self._check_saved_remote_slots()
        self.persist()
        for episode, record in list(self.reservations.items()):
            if not self._end_if_finished(episode, record):
                lifetime = self._lifetime(record)
                self._watch_owner(record.owner)
                self._watch_scope(lifetime, episode)
        self._prune_places()
        for request in self.placement_requests.values():
            self.prerequisites[request.episode] = (placement.TokenNotRequired()
                if isinstance(request.prerequisite, placement.TokenNotRequired) else placement.TokenRequired())
            if request.owner.host == self.host and self._live(wire.Owner(request.owner.pid, request.owner.start_time)):
                self._watch_owner(request.owner)
        for holder in self._claim_holders():
            if self._live(holder):
                self._watch_owner(holder)
        for pending in self.pending_cloud_groups.values():
            coordinator = pending.group.coordinator
            if self.proc.owner_start(coordinator.pid) == LiveOwnerIdentity(coordinator.start_time):
                self._watch_owner(coordinator)

    def _check_saved_remote_slots(self) -> None:
        guests = {key: saved for key, saved in self.assignments.items() if _holds_consumed_guest_slot(saved)}
        self.manual_guest_settlement = {key for key, saved in guests.items()
            if len(guests) > 1
            or self.current_assignments.get(saved.assignment.episode) != key and not _guest_retry_released(saved)}
        guest_episodes = {guests[key].assignment.episode for key in self.manual_guest_settlement}
        scalers = {key for key, saved in self.assignments.items() if _holds_scaler_slot(saved)
                   and (saved.assignment.episode in guest_episodes
                        or self.current_assignments.get(saved.assignment.episode) != key)}
        if not self.manual_guest_settlement and not scalers:
            return
        python = str(Path(__file__).resolve().parents[1] / "lib/py")
        steps: list[str] = []
        for key in sorted(self.manual_guest_settlement):
            saved = guests[key]
            assignment = saved.assignment
            root = target_config.build_targets_state_root().absolute()
            command = ["env", f"BUILD_TARGETS_STATE_DIR={root}", python,
                       "-m", "scripts.build_targets.mac_linux", "--reconcile-end",
                       assignment.episode, str(placement.scaler_attempt_number(assignment.attempt))]
            steps.append(f"{key!r} (queue unit: run {shlex.join(command)})")
        for key in sorted(scalers):
            command = [python, "-m", "scripts.aws_target.cloud_gate", "--reconcile", "--directory",
                       str(target_config.ssh_target_state_directory("aws"))]
            steps.append(f"{key!r} (ledger-wide cleanup, queue unit: run {shlex.join(command)})")
        message = "memory admission: placement settlement requires manual recovery. " + ", ".join(steps)
        print(message, file=sys.stderr, flush=True)
        if not switch.allowed(PLACEMENT_ALERT):
            return
        try:
            thread = threading.Thread(target=self.settlement_alert_send.send_build_queue_alert, args=(message,),
                                      name="admission-settlement-alert", daemon=True)
            thread.start()
        except RuntimeError as error:
            print(f"memory admission: cannot send the settlement alert: {error}", file=sys.stderr)

    def _end_if_finished(self, episode: str, record: ReservationRecord) -> bool:
        lifetime = self._lifetime(record)
        if (not isinstance(record.finalization, NoFinalizationIntent)
                or not isinstance(record.ending, NotEnding) or isinstance(lifetime, gate.EndedStep)):
            with retry_cleanup(Path(record.path)):
                self._end(episode, record.ending if not isinstance(record.ending, NotEnding) else OwnerExited())
            return episode not in self.reservations
        return False

    def _live_reservation_ids(self) -> set[str]:
        return {record.reservation_id for record in self.reservations.values()}

    def _inputs_with_current_slots(self, inputs: records.QueueInputs,
                                   ordered: list[tuple[Path, records.RankedWaiter]]) -> records.QueueInputs:
        self._claim_slots(ordered)
        remaining = gate.inputs_after_reservations_end(inputs, self._live_reservation_ids())
        occupied = self._occupied_local_cargo_folders()
        local_owners = {records.waiter_owner(row) for _, row in remaining.ordered}
        folders = {owner: request.constraints.cargo_folder
                   for episode, waiting in self.waiters.items()
                   if (owner := records.waiter_owner(waiting.row)) in local_owners
                   and (request := self.placement_requests.get(episode)) is not None
                   and isinstance(request.constraints.cargo_folder, placement.CargoFolder)}
        for waiting in self.waiters.values():
            owner = records.waiter_owner(waiting.row)
            if owner in local_owners and isinstance(waiting.cargo_folder, placement.CargoFolder):
                _ = folders.setdefault(owner, waiting.cargo_folder)
        if occupied:
            for key, slot in list(self.slots.items()):
                if isinstance(slot, records.ContinuationSlot) and folders.get(slot.owner) in occupied:
                    self._return_slot(key)
        return replace(remaining, slots=tuple(self.slots.values()), cargo_folders=folders,
                       occupied_cargo_folders=occupied, cargo_folder_holders=self._cargo_folder_holders(),
                       verify_run_owners=self._verify_run_owners(),
                       planned_hold_order=self._planned_hold_order(ordered))

    def _planned_hold_order(self, ordered: list[tuple[Path, records.RankedWaiter]]) -> records.PlannedHoldOrder:
        """Find each planned successor in the same order that the admission pass uses."""
        planned = self.planned_slots
        if not planned:
            return records.PlannedHoldOrder()
        positions: dict[str, int] = {}
        steps: dict[LiveBuildRun, list[tuple[int, int]]] = {}
        for position, (_, row) in enumerate(ordered):
            positions[records.waiter_owner(row)] = position
            place = self.places.get(_place_key(wire.Owner(row["pid"], row["start_time"]), row["since"]))
            if place is None:
                continue
            submitted = self.placement_requests.get(place.episode)
            if submitted is not None and isinstance(submitted.purpose, placement.SpeculativeCopy):
                continue
            waiting = self.waiters.get(place.episode)
            request = waiting.request if submitted is None and waiting is not None else submitted
            if (isinstance(request, (wire.AdmitRequest, wire.PlacementRequest))
                    and isinstance(request.run, wire.RunIdentity) and isinstance(request.plan, records.StepPlan)):
                steps.setdefault(_live_run(request.run), []).append((request.plan.number, position))
        successors: dict[str, int] = {}
        for reservation, slot in planned.items():
            state = self.slots[reservation]
            if isinstance(state, records.ContinuationSlot) and state.owner in positions:
                successors[reservation] = positions[state.owner]
            elif isinstance(lifetime := slot.lifetime, records.PlannedHold):
                successor = next((position for number, position in steps.get(slot.run, ())
                                  if number >= lifetime.plan.number), None)
                if successor is not None:
                    successors[reservation] = successor
        return records.PlannedHoldOrder(positions, successors)

    def _refresh_pass_slots(self, inputs: records.QueueInputs,
                            ordered: list[tuple[Path, records.RankedWaiter]]) -> records.QueueInputs:
        waiting_owners = {records.waiter_owner(waiting.row) for waiting in self.waiters.values()}
        local_paths = {path for path, row in inputs.ordered if records.waiter_owner(row) in waiting_owners}
        inputs = replace(inputs, ordered=[(path, row) for path, row in ordered if path in local_paths])
        return self._inputs_with_current_slots(inputs, ordered)

    @property
    def planned_slots(self) -> dict[str, records.BetweenStepsSlot]:
        return {key: slot for key, state in self.slots.items()
                if isinstance((slot := gate.between_steps(state)).lifetime, records.PlannedHold)}

    def persist(self, *, before_reload: bool = False) -> None:
        """Write state.json when a value that a restart needs changed.

        A caller's version and a waiting request's newer estimate time start no write (List 203): the next send of
        that caller gives both again. They go to disk with the next write, and always before a reload.
        """
        if self.stopped:
            return
        if self.moves.moves or self.moves.refusals:
            self._prune_moves()
        self.source_alert_jobs = [job for job in self.source_alert_jobs if not job.delivered]
        now = self.clock.now()
        live_callers: dict[str, str] = {}
        for key, version in self.caller_versions.items():
            pid, separator, start_time = key.partition("-")
            if separator and pid.isdecimal() and self._live(wire.Owner(int(pid), start_time)):
                live_callers[key] = version
        self.caller_versions = live_callers
        live_reservations = self._live_reservation_ids()
        live_dispatches = {"dispatch:" + key for key, saved in self.assignments.items()
                           if isinstance(saved.state, placement.CurrentAssignment)}
        protected_keys = self.reservations.keys() | live_dispatches
        for key in tuple(self.ledger.live):
            entry = self.ledger[key]
            if key not in protected_keys and entry.reservation not in live_reservations:
                self.ledger[key] = replace(entry, ended_at=now)
        if not isinstance(self.last_usable_configuration, NoPass):
            replay_cutoff = now - self.last_usable_configuration.replay_retention_seconds
            self.ledger.expire(replay_cutoff, protected_keys, live_reservations)
            self.placement_replacements.expire(replay_cutoff, set(), set())
            self._prune_ended_placements(now - self.last_usable_configuration.ended_placement_seconds)
        self.remote_verify_slots = {attempt: key for attempt, key in self.remote_verify_slots.items()
                                    if self._remote_verify_step_active(attempt)}
        state = ServiceState(self.reservations, self.places, self.ledger, self.spacing,
            self.build_history_generation, self.run_places, self.caller_versions,
            (*self.lifecycle_outbox, *(job.entry for job in self.source_alert_jobs)),
            self.placement_requests, self.assignments, self.current_assignments, self.pending_cloud_groups,
            queue_pins=self.queue_pins, moves=self.moves, verify_run_slots=self.verify_run_slots,
            held_places=self.held_places, placement_replacements=self.placement_replacements,
            mac_outages=self.mac_outages, pending_guest_cleanup_actions=tuple(sorted(self.pending_guest_cleanup_actions)),
            remote_verify_slots=self.remote_verify_slots,
            planned_slots=self.planned_slots, ended_step_plans=self.ended_step_plans,
            machine_permissions=self.machine_permissions, pinned_episodes=self.pinned_episodes, run_steps=self.run_steps,
            placement_request_digests=self.placement_request_digests, mac_off_readings=self.mac_off_readings)
        encodings: dict[tuple[str, str], DurableRecordEncoding] = {}
        changed = False

        def encoded_record(name: str, key: str, value: object) -> DurableRecordEncoding:
            nonlocal changed
            previous = self.durable_encodings.get((name, key))
            if previous is None or previous.value != value:
                changed = changed or not self._next_send_restores(name, key, previous, value)
                previous = DurableRecordEncoding(durable_copy(value), wire.encode_record(value),
                    previous.key if previous is not None else json.dumps(key, ensure_ascii=False))
            encodings[name, key] = previous
            return previous

        parts: list[tuple[str, str]] = []
        for member in fields(state):
            if member.name == "guest_reconcile_starts":
                continue
            value = cast(object, getattr(state, member.name))
            if isinstance(value, ReplayLedger):
                previous = self.durable_encodings.get((member.name, ""))
                if previous is None or previous.value != value.revision:
                    changed = True
                    previous = DurableRecordEncoding(value.revision, self._encoded_replay_ledger(member.name, value), "")
                encodings[member.name, ""] = previous
                encoded_value = previous.encoded
            elif isinstance(value, dict):
                entries = (encoded_record(member.name, key, item)
                           for key, item in cast(dict[str, object], value).items())
                encoded_value = "{" + ",".join(record.key + ":" + record.encoded for record in entries) + "}"
            else:
                encoded_value = encoded_record(member.name, "", value).encoded
            parts.append((member.name, encoded_value))
        # A caller that ended takes only its version away.
        changed = changed or any(name != "caller_versions" for name, _ in encodings.keys() ^ self.durable_encodings.keys())
        if changed or before_reload or self._guest_reconcile_starts_pending:
            prefix = '{"kind":"ServiceState",' + ",".join(json.dumps(name) + ":" + value for name, value in parts)
            with self.state_write_lock:
                self.guest_reconcile_starts = {
                    key: started for key, started in self.guest_reconcile_starts.items()
                    if (saved := self.assignments.get(key)) is not None and _holds_consumed_guest_slot(saved)}
                wrote = self._write_service_state(prefix)
            if wrote:
                self.fault("after_state_write")
        self.durable_encodings = encodings
        self._write_episode_files()
        self._submit_source_alert_jobs()
        self._drain_lifecycle()

    def _next_send_restores(self, name: str, key: str, previous: DurableRecordEncoding | None, value: object) -> bool:
        """True when a crash may lose this change, because the caller's next send brings the value again (List 203)."""
        if name == "caller_versions":
            return True
        if previous is None or key in self.current_assignments:
            return False
        if name == "placement_request_digests":
            # A request that changed in more than its estimate time starts the write itself.
            return True
        return (isinstance(value, wire.PlacementRequest) and isinstance(previous.value, wire.PlacementRequest)
                and _with_estimate_time(previous.value, _estimate_time(value)) == value)

    def _write_episode_files(self) -> None:
        """Keep one line in admission/episodes/<episode> for each placement request (L3203).

        A verify waiter compares the line of its own file, so a change wakes only the run of that episode.
        The line is one of these:
        - "waiting <kind>": the service changes this line when the kind changes or the run must ask (episode_wait_line)
        - "waiting": only a new ask moves the run on, or no pass named the wait yet
        - "assigned <provider> <target>", or "available <provider> <target>" while the attempt may start
        A file is replaced only when its line changes. The file of an ended episode is removed.
        The first call removes every file it does not know, so a file from an earlier run does not stay.
        That call keeps the line of a wait from before a load, so a load wakes no waiter.
        """
        folder = self.state_dir / "episodes"
        written = self.episode_lines
        if written is None:
            self.writes.require(folder)
            folder.mkdir(exist_ok=True)
            written = {path.name: path.read_text(errors="replace") for path in folder.iterdir()}
        lines: dict[str, str] = {}
        for episode in self.placement_requests:
            if store.EPISODE_FILE_NAME.fullmatch(episode) is None:
                continue
            saved = self.assignments.get(self.current_assignments.get(episode, ""))
            if saved is None or not isinstance(saved.state, placement.CurrentAssignment):
                last = written.get(episode, "").strip()
                kept = last if last.startswith(_ASK_AGAIN) else _ASK_AGAIN
                lines[episode] = f"{self.episode_waits.get(episode, '') or kept}\n"
                continue
            destination = saved.assignment.destination
            word = "available" if isinstance(saved.permission, placement.PermissionAvailable) else "assigned"
            lines[episode] = f"{word} {destination.provider} {destination.target}\n"
        for episode in written.keys() - lines.keys():
            (folder / episode).unlink(missing_ok=True)
        for episode, line in lines.items():
            if written.get(episode) != line:
                write_text_atomic(folder / episode, line)
        self.episode_lines = lines

    def _encoded_replay_ledger(self, name: str, ledger: ReplayLedger) -> str:
        """Encode a replay ledger as wire.encode_record does, and encode again only the entries that changed."""
        saved = self.replay_entry_encodings.get(name, {})
        current: dict[str, tuple[ReplayEntry, str]] = {}
        for key, entry in ledger.items():
            kept = saved.get(key)
            current[key] = (kept if kept is not None and kept[0] is entry
                            else (entry, json.dumps(key, ensure_ascii=False) + ":" + wire.encode_record(entry)))
        self.replay_entry_encodings[name] = current
        return "{" + ",".join(text for _, text in current.values()) + "}"

    def _write_service_state(self, prefix: str) -> bool:
        """Write the queue snapshot and reconcile times under the state write lock."""
        encoded = prefix + ',"guest_reconcile_starts":' + wire.encode_record(self.guest_reconcile_starts) + "}"
        wrote = encoded != self._persisted
        if wrote:
            write_text_atomic(self.state_dir / "state.json", encoded)
            self._persisted = encoded
        self._persisted_state_prefix = prefix
        self._guest_reconcile_starts_pending = False
        return wrote

    def _record_guest_reconcile_start(self, attempt: str) -> None:
        """Save the start with the last published queue snapshot."""
        with self.state_write_lock:
            saved = self.assignments.get(attempt)
            if saved is None or not _holds_consumed_guest_slot(saved):
                return
            self.guest_reconcile_starts[attempt] = self.clock.now()
            self._guest_reconcile_starts_pending = True
            _ = self._write_service_state(self._persisted_state_prefix)

    def _submit_source_alert_jobs(self) -> None:
        folders: set[str] = set()
        for job in self.source_alert_jobs:
            pending = job.entry
            if pending.prefix in folders:
                continue
            folders.add(pending.prefix)
            # Persist this entry's completion before starting the next entry for the folder.
            if job.future is None:
                self._submit_source_alert(job)

    def _submit_source_alert(self, job: SourceAlertJob) -> None:
        pending = job.entry
        if isinstance(pending, SourceAlert):
            action = partial(admission_alerts.deliver_source_refusal, pending, now=self.clock.now, send=self.source_alert_send.send)
        else:
            action = partial(clear_source_refusal, pending.prefix, pending.observed_at)
        future = self.alerts.submit(action)
        job.future = future
        future.add_done_callback(self._wake_for_source_alert)

    def _retry_failed_source_alerts(self) -> None:
        """Send each failed alert again. Only the source check calls this, so its interval is the wait.

        A new entry waits for persist, which saves it before the sender can run it.
        """
        for job in self.source_alert_jobs:
            if job.failed:
                self._submit_source_alert(job)

    def _wake_for_source_alert(self, job: Future[bool]) -> None:
        if job.exception() is None and job.result():
            self.alerts.wake(self.alert_events)

    def _unwatch(self, descriptor: int) -> None:
        _ = self.watchers.pop(descriptor, None)
        try:
            self.epoll.unregister(descriptor)
        except (OSError, FileNotFoundError):
            pass
        os.close(descriptor)

    def _watch_owner(self, owner: wire.Owner | placement.SubmittingOwner) -> None:
        if isinstance(owner, placement.SubmittingOwner):
            if owner.host != self.host:
                return
            owner = wire.Owner(owner.pid, owner.start_time)
        if any(isinstance(watch, OwnerWatch) and watch.owner == owner for watch in self.watchers.values()):
            return
        try:
            descriptor = self.proc.pidfd(owner.pid)
        except (OSError, ProcessLookupError):
            return
        try:
            self.epoll.register(descriptor, select.EPOLLIN)
        except OSError:
            os.close(descriptor)
            return
        self.watchers[descriptor] = OwnerWatch(owner)

    def _watch_scope(self, lifetime: gate.StepLifetime,
                     episode: str) -> None:
        if not isinstance(self.system_reader, NoSystemReader) or not isinstance(lifetime, gate.PopulatedStepScope):
            return
        path = lifetime.directory / "cgroup.events"
        for descriptor, watch in list(self.watchers.items()):
            if isinstance(watch, ScopeWatch) and watch.episode == episode:
                if watch.path == path:
                    return
                self._unwatch(descriptor)
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            return
        try:
            self.epoll.register(descriptor, select.EPOLLPRI | select.EPOLLERR)
            self.watchers[descriptor] = ScopeWatch(path, episode)
            _ = os.read(descriptor, 4096)
        except OSError:
            self._unwatch(descriptor)

    def _prune_watches(self) -> None:
        owners = self._watch_owners()
        for descriptor, watch in list(self.watchers.items()):
            if (isinstance(watch, OwnerWatch) and watch.owner not in owners
                    or isinstance(watch, ScopeWatch) and watch.episode not in self.reservations):
                self._unwatch(descriptor)

    def _watch_owners(self) -> set[wire.Owner]:
        """Name each owner whose exit can change a decision."""
        owners = {record.owner for record in self.reservations.values()}
        owners.update(waiting.request.owner for waiting in self.waiters.values())
        owners.update(place.owner for place in self.places.values())
        owners.update(wire.Owner(place.run.pid, place.run.start_time) for place in self.run_places.values())
        owners.update(slot.owner for slot in self.verify_run_slots.values())
        owners.update(wire.Owner(request.owner.pid, request.owner.start_time)
                      for request in self.placement_requests.values() if request.owner.host == self.host)
        owners.update(self._claim_holders())
        owners.update(pending.group.coordinator for pending in self.pending_cloud_groups.values())
        return owners

    def _local_hold_reasons(self) -> dict[str, records.HomeHeld | records.ReadingUnavailable]:
        """Hold each local waiter that a natedev hold applies to, at each pass."""
        if self.host != "natedev":
            return {}
        waiting = {episode: item for episode, item in self.waiters.items()
                   if isinstance(item.request, wire.AdmitRequest) and isinstance(item.request.place, wire.LocalPlace)}
        if not waiting:
            return {}
        from scripts.build_hold import build_hold
        from scripts.build_targets import build_targets

        try:
            directory = build_hold.holder_directory()
            holds = build_hold.home_holds(directory)
        except OSError as error:
            # The enforcer stays the guard for other local steps while the hold state is unreadable.
            return {episode: records.ReadingUnavailable(f"natedev hold state is unreadable: {error}")
                    for episode, item in waiting.items() if isinstance(item.request, ServiceEstimatedAdmission)}
        if not holds.in_force:
            return {}
        reasons: dict[str, records.HomeHeld | records.ReadingUnavailable] = {}
        own_keys: dict[OwningSession | NoOwningSession, str] = {}
        for episode, item in waiting.items():
            request = item.request
            if not isinstance(request, wire.AdmitRequest):
                continue
            session = request.session
            if isinstance(session, wire.SessionNotSent):
                # An older client names only its own session, in its queue row.
                session_id = item.row.get("session_id", "")
                session = OwningSession(session_id) if session_id else NoOwningSession()
            if session not in own_keys:
                try:
                    own_keys[session] = build_targets.own_hold_key(session, directory)
                except OSError:
                    # The staff record is unreadable: no hold is the step's own, so the step waits.
                    own_keys[session] = ""
            owner = request.owner
            lineage = build_targets.read_caller_lineage(self.proc.path, owner.pid, owner.start_time)
            blocking = build_targets.blocking_hold(holds, own_keys[session], lineage)
            if isinstance(blocking, build_hold.Holder):
                reasons[episode] = records.HomeHeld(blocking.name, blocking.purpose, blocking.words)
        return reasons

    def _ordered_waiters(self) -> list[tuple[Path, records.RankedWaiter]]:
        """Collect the present queue rows."""
        rows: list[tuple[Path, records.RankedWaiter]] = []
        for waiting in self.waiters.values():
            if isinstance(waiting.request, wire.AdmitRequest) and isinstance(waiting.request.place, wire.CloudPlace):
                if isinstance(waiting.request.place.group, status_wire.NoCloudGroup):
                    row_id = _cloud_wait_id(waiting.request.episode, waiting.request.place)
                    row = gate.rank_waiter({**waiting.row, "move_id": row_id})
                    rows.append((self.state_dir / records.waiter_owner(row), row))
                continue
            row = gate.rank_waiter(waiting.row)
            run = waiting.request.run if isinstance(waiting.request, wire.AdmitRequest) else wire.NO_RUN
            row["order_since"] = self._order_since(row["since"], run, records.waiter_job_start(row))
            rows.append((self.state_dir / records.waiter_owner(row), row))
        for request in self.placement_requests.values():
            if request.episode in self.waiters or not self._placement_waiting(request):
                continue
            row = gate.rank_waiter(self._placement_row(request))
            row["order_since"] = self._order_since(row["since"], request.run, records.waiter_job_start(row))
            rows.append((self.state_dir / records.waiter_owner(row), row))
        for key, pending in self.pending_cloud_groups.items():
            group = pending.group
            row_id = CLOUD_GROUP_ROW + key
            row = gate.rank_waiter(records.Waiter(pid=group.coordinator.pid, start_time=group.coordinator.start_time,
                since=group.started_at, need=0, unit=pending.unit, session_id=pending.session_id, move_id=row_id))
            rows.append((self.state_dir / row_id, row))
        return rows

    def _queue_order(self) -> list[tuple[Path, records.RankedWaiter]]:
        return self._visible_queue_order(self._full_queue_order(self._ranked_waiters()))

    def _ranked_waiters(self) -> list[tuple[Path, records.RankedWaiter]]:
        rows = self._ordered_waiters()
        present = {row.get("move_id") for _, row in rows}
        for place in self.places.values():
            if place.move_id and place.move_id not in present:
                grant = self.reservations.get(place.episode)
                row: records.Waiter = (grant.queue_waiter if grant is not None else
                    {**place.queue_identity, "need": 0, "ci_runner": place.ci_runner})
                if grant is None and place.item is not None:
                    row["item"] = place.item
                if isinstance(place.run_kind, placement.MergeTestRun):
                    row = {**row, "run_kind": place.run_kind}
                if isinstance(place.ci_job_start, records.JobStart):
                    row = {**row, "ci_job_start": place.ci_job_start}
                if isinstance(place.github_run, records.GitHubRun):
                    row = {**row, "github_run": place.github_run}
                ranked = gate.rank_waiter({**row, "move_id": place.move_id,
                    "order_since": self._order_since(place.since, place.run, place.ci_job_start)})
                key = records.waiter_owner(row) if grant is not None else place.move_id
                rows.append((self.state_dir / key, ranked))
        return sorted(rows, key=lambda item: self._waiter_order(item[1]))

    def _waiter_run_place(self, row: records.Waiter) -> wire.RunPlace | None:
        place = self.places.get(_place_key(wire.Owner(row["pid"], row["start_time"]), row["since"]))
        if place is not None and isinstance(place.run, wire.RunIdentity):
            return self.run_places.get(records.run_owner(place.run.pid, place.run.start_time))
        return None

    def _waiter_order(self, row: records.RankedWaiter
                      ) -> tuple[bool, float, tuple[int, str], float, int, float, int]:
        # Merge test runs go before standard runs in each line (List 1670).
        standard = not isinstance(row.get("run_kind"), placement.MergeTestRun)
        order_since, since, pid = gate.waiter_order(row)
        row_id = row.get("move_id", "")
        group_order = (1, "")
        if row_id.startswith(CLOUD_GROUP_ROW):
            pending = self.pending_cloud_groups[row_id.removeprefix(CLOUD_GROUP_ROW)]
            order_since, tie, key = status_wire.cloud_queue_time(wire.CloudPlace(pending.target, pending.group), since)
            group_order = (tie, key)
        place = self._waiter_run_place(row)
        if place is not None and order_since == place.since:
            # Keep the run rank. Sort its steps by arrival time.
            return standard, order_since, group_order, place.since, place.first_owner.pid, since, pid
        return standard, order_since, group_order, since, pid, since, pid

    def _full_queue_order(self, ranked: list[tuple[Path, records.RankedWaiter]]
                          ) -> list[tuple[Path, records.RankedWaiter]]:
        rows = self._saved_rows(ranked)
        return [rows[row_id] for row_id in self._queue_ids(rows) if row_id in rows]

    def _full_queue_ids(self) -> list[str]:
        """Return the full order of waiting ids and kept place ids."""
        return [row_id for row_id in self._queue_ids(self._saved_rows(self._ranked_waiters()))
                if not row_id.startswith((CLOUD_REQUEST_ROW, CLOUD_GROUP_ROW))]

    def _saved_rows(self, ranked: list[tuple[Path, records.RankedWaiter]]
                    ) -> dict[str, tuple[Path, records.RankedWaiter]]:
        saved = {place.move_id for place in self.places.values() if place.move_id}
        return {row_id: (path, row) for path, row in ranked if (row_id := row.get("move_id", ""))
                and (row_id in saved or row_id.startswith((CLOUD_REQUEST_ROW, CLOUD_GROUP_ROW)))}

    def _queue_ids(self, rows: Mapping[str, tuple[Path, records.RankedWaiter]]) -> list[str]:
        """Order the waiting ids and the kept place ids by rank, then apply the move pins (List 835)."""
        merge_tests = {row_id for row_id, (_, row) in rows.items()
                       if isinstance(row.get("run_kind"), placement.MergeTestRun)}
        standard = [row_id for row_id in rows if row_id not in merge_tests]
        kept, counts = records.kept_place_order(self.held_places, (rows[row_id][1] for row_id in standard),
                                                gate.waiter_order)
        kept_ids = [records.kept_id(place) for place in kept]
        merge_order = [row_id for row_id in rows if row_id in merge_tests]
        order: list[str] = []
        placed = 0
        for row_id, count in zip(standard, counts, strict=True):
            order.extend(kept_ids[placed:max(placed, count)])
            placed = max(placed, count)
            order.append(row_id)
        order.extend(kept_ids[placed:])
        return pinned_order(merge_order, self.queue_pins) + pinned_order(order, self.queue_pins)

    def _move_group(self, order: Sequence[str], row_id: str) -> tuple[str, ...]:
        """Read the current order of rows in the moved row's group."""
        merge_tests = {place.move_id for place in self.places.values()
                       if isinstance(place.run_kind, placement.MergeTestRun)}
        merge = row_id in merge_tests
        return tuple(member for member in order if (member in merge_tests) == merge)

    def _visible_queue_order(self, ordered: list[tuple[Path, records.RankedWaiter]]
                             ) -> list[tuple[Path, records.RankedWaiter]]:
        visible = {waiting.row.get("move_id") for waiting in self.waiters.values()}
        reservations = self.last_inputs.reservations if isinstance(self.last_inputs, records.QueueInputs) else ()
        counted = {row.get("reservation_id") for row in reservations}
        for record in self.reservations.values():
            if record.reservation_id in counted:
                # The pass already shows this grant in Running.
                continue
            place = self.places.get(_place_key(record.owner, record.queue_waiter["since"]))
            if place is not None and place.episode == record.episode and place.move_id:
                visible.add(place.move_id)
        for request in self.placement_requests.values():
            if request.episode in self.waiters or not self._placement_waiting(request):
                continue
            place = self.places.get(_place_key(request.owner, request.since))
            if place is not None and place.episode == request.episode:
                visible.add(place.move_id)
        return [(path, row) for path, row in ordered if row.get("move_id") in visible]

    def _current_move_line(self, rows: list[tuple[Path, records.RankedWaiter]],
                           movable: set[str], positions: Mapping[str, int]) -> records.QueueMoveLine:
        shown = {row.get("move_id", "") for _, row in rows if positions.get(records.waiter_owner(row), 1)}
        held = {records.kept_id(place): place for place in self.held_places}
        members: list[records.QueueMoveMember] = []
        kept: list[records.HeldPlace] = []
        full_order = tuple(self._full_queue_ids())
        # A kept place moves like a waiting step; it has no owner to check (List 835).
        for row_id in full_order:
            if row_id in held:
                kept.append(held[row_id])
            elif row_id in shown:
                members.append(records.QueueMoveMember(row_id, movable=row_id in movable, kept_before=len(kept)))
        return self._revise_move_line(tuple(members), tuple(place.failed_run for place in kept),
                                      tuple(records.QueueMoveMember(records.kept_id(place)) for place in kept),
                                      full_order)

    def _hidden_speculative_waits(self) -> set[str]:
        # A speculative copy still waits for placement while its parent holds local memory.
        return {place.move_id for request in self.placement_requests.values()
                if isinstance(request.purpose, placement.SpeculativeCopy)
                and (parent := self.reservations.get(request.purpose.parent_episode)) is not None
                and isinstance(parent.place, wire.LocalPlace)
                and (place := self.places.get(_place_key(request.owner, request.since))) is not None
                and place.episode == request.episode}

    def _scaler_fallback_waits(self) -> set[str]:
        # A run with a current scaler assignment shows in Running; its natedev fallback place is not shown.
        return {place.move_id for request in self.placement_requests.values()
                if (saved := self.assignments.get(self.current_assignments.get(request.episode, ""))) is not None
                and saved.assignment.destination.provider == "scaler"
                and isinstance(saved.state, placement.CurrentAssignment)
                and (place := self.places.get(_place_key(request.owner, request.since))) is not None
                and place.episode == request.episode and place.move_id}

    def _published_queue_order(self, ordered: list[tuple[Path, records.RankedWaiter]], hidden: set[str]
                               ) -> list[tuple[Path, records.RankedWaiter]]:
        candidates = self.last_inputs.placement_candidates if isinstance(self.last_inputs, records.QueueInputs) else {}
        running = self._scaler_fallback_waits()
        return [(path, row) for path, row in ordered if row.get("move_id") not in running
                and (row.get("move_id") not in hidden
                     or any(is_mac_linux_guest(candidate.destination)
                            for candidate in candidates.get(records.waiter_owner(row), ())))]

    @property
    def move_line(self) -> records.QueueMoveLine:
        return self.move_revision.line

    def _revise_move_line(self, members: tuple[records.QueueMoveMember, ...], kept_runs: tuple[str, ...],
                          kept: tuple[records.QueueMoveMember, ...], full_order: tuple[str, ...]
                          ) -> records.QueueMoveLine:
        previous = self.move_revision
        line = previous.line
        first_place = len(self.lost_move_ids)
        if (members != line.members or kept_runs != line.kept_runs or kept != line.kept
                or self.queue_pins != previous.pins or full_order != previous.full_order
                or first_place != previous.first_place):
            self.previous_move_revisions.append(previous)
            line = records.QueueMoveLine(uuid.uuid4().hex, members, kept_runs=kept_runs, kept=kept)
            self.move_revision = QueueMoveRevision(line, self.queue_pins, full_order, first_place)
        return self.move_line

    def _movable_wait_ids(self, *, check_owners: bool = False) -> set[str]:
        """A waiting row of a natedev caller can move, whichever host it waits for (List 836)."""
        movable = {waiting.row.get("move_id", "") for episode, waiting in self.waiters.items()
            if episode not in self.current_assignments and waiting.row.get("move_id")
            and (not check_owners or
                self.proc.owner_start(waiting.request.owner.pid) == LiveOwnerIdentity(waiting.request.owner.start_time))
            and ((request := self.placement_requests.get(episode)) is None or request.owner.host == self.host)}
        # A wait for another host only has no local waiter. Its place still moves.
        for request in self.placement_requests.values():
            if (request.episode in self.waiters or request.owner.host != self.host
                    or not self._placement_waiting(request)):
                continue
            place = self.places.get(_place_key(request.owner, request.since))
            if place is not None and place.episode == request.episode and place.move_id:
                movable.add(place.move_id)
        if self.lost_move_ids:
            movable.difference_update(self.lost_move_ids)
        return movable

    def _prune_runs(self) -> None:
        now = self.clock.now()
        for key, run in tuple(self.ended_step_plans.items()):
            if not self._run_alive(run):
                del self.ended_step_plans[key]
        for key, steps in tuple(self.run_steps.items()):
            if not self._run_alive(steps.run):
                del self.run_steps[key]
        for key, slot in list(self.slots.items()):
            if (not self._run_alive(gate.between_steps(slot).run)
                    or not gate.slot_in_force(slot, now)):
                del self.slots[key]
        held_before = self.held_places
        ended: list[wire.RunPlace] = []
        for key, place in list(self.run_places.items()):
            owner = wire.Owner(place.run.pid, place.run.start_time)
            if self._live(owner):
                self._watch_owner(owner)
            else:
                del self.run_places[key]
                ended.append(place)
        for place in ended:
            self._keep_place(place, now)
        self._end_held_places(now)
        # Save each held place change at once, so a restart writes no second end event.
        if self.held_places is not held_before:
            self.persist()

    def _free_claim(self, owner: str) -> None:
        for key, slot in list(self.slots.items()):
            if isinstance(slot, records.ContinuationSlot) and slot.owner == owner:
                if gate.slot_in_force(slot.slot, self.clock.now()) and self._run_alive(slot.slot.run):
                    self.slots[key] = slot.slot
                else:
                    del self.slots[key]

    def _return_slot(self, key: str) -> None:
        slot = gate.between_steps(self.slots[key])
        if isinstance(slot.lifetime, records.PlannedHold):
            self.slots[key] = slot
        else:
            del self.slots[key]

    def _prune_verify_run_slots(self, owner_exit: OwnerWatch | None = None) -> None:
        for key, slot in list(self.verify_run_slots.items()):
            ended = owner_exit is not None and owner_exit.owner == slot.owner
            if not ended and owner_may_be_live(self.proc.owner_start(slot.owner.pid), slot.owner.start_time):
                self._watch_owner(slot.owner)
            elif not self._verify_slot_in_use(slot):
                del self.verify_run_slots[key]

    def _verify_slot_in_use(self, slot: VerifyRunSlot) -> bool:
        return any(reservation_uses_verify_slot(record, slot) for record in self.reservations.values())

    def _verify_run_owners(self) -> dict[str, frozenset[str]]:
        owners: dict[str, set[str]] = {}
        for slot in self.verify_run_slots.values():
            owners.setdefault(slot.repository, set()).add(slot.run_key)
        return {repository: frozenset(runs) for repository, runs in owners.items()}

    def _finish_verify_grant(self, reservation: str, *, started: bool) -> None:
        for key, slot in self.verify_run_slots.items():
            if not isinstance(slot.use, PendingVerifyGrants) or reservation not in slot.use.reservations:
                continue
            remaining = slot.use.reservations - {reservation}
            if started:
                self.verify_run_slots[key] = replace(slot, use=UsedVerifySlot())
            elif remaining:
                self.verify_run_slots[key] = replace(slot, use=PendingVerifyGrants(remaining))
            else:
                del self.verify_run_slots[key]
            return

    def _retire_verify_grant(self, record: ReservationRecord) -> None:
        self._finish_verify_grant(record.reservation_id, started=False)
        for slot in tuple(self.verify_run_slots.values()):
            if reservation_uses_verify_slot(record, slot):
                self._release_unused_verify_slot(slot)

    def _verify_slot_owners(self, owner: wire.Owner, run: wire.RunIdentity | wire.NoRun,
                            repository: str, *, save_lineage: bool = False) -> tuple[wire.Owner, ...]:
        if VerifyRunSlot(repository, owner).key in self.verify_run_slots:
            return (owner,)
        inherited = isinstance(run, wire.RunIdentity) and run.pid != owner.pid
        slot_exists = any(slot.repository == repository for slot in self.verify_run_slots.values())
        if not save_lineage and not inherited and not slot_exists:
            return (owner,)
        child = self.proc.owner_process(owner.pid)
        if not isinstance(child, gate.ProcessIdentity) or child.start != owner.start_time:
            return (owner,)
        lineage = {owner.pid: child}
        own_run: tuple[wire.Owner, ...] = ()
        while child.parent > 0 and child.parent not in lineage:
            pid = child.parent
            parent = self.proc.owner_process(pid)
            if not isinstance(parent, gate.ProcessIdentity) or int(parent.start) > int(child.start):
                break
            lineage[pid] = parent
            ancestor = VerifyRunSlot(repository, wire.Owner(pid, parent.start))
            holds_slot = ancestor.key in self.verify_run_slots
            if holds_slot or isinstance(run, wire.RunIdentity) and run == wire.RunIdentity(pid, parent.start):
                # Check for process exit or reparenting during the walk.
                if not all(self.proc.owner_process(pid) == identity for pid, identity in lineage.items()):
                    return own_run or (owner,)
                if holds_slot:
                    # A later local step of the inner run can take a slot of its own.
                    return (ancestor.owner, *own_run) if save_lineage else (ancestor.owner,)
                # A run above this run can hold the slot, as a merge run does for its push check.
                own_run = (ancestor.owner,)
                if not slot_exists:
                    return own_run
            child = parent
        if own_run:
            return own_run
        if save_lineage and all(self.proc.owner_process(pid) == identity for pid, identity in lineage.items()):
            return tuple(wire.Owner(pid, identity.start) for pid, identity in lineage.items())
        return (owner,)

    def _authorize_remote_verify_slot(self, request: wire.PlacementRequest, attempt: str) -> None:
        if request.owner.host != self.host or not isinstance(request.identity.verify, records.VerifyCall):
            return
        repository = profile_repository_name(request.profile)
        owner = wire.Owner(request.owner.pid, request.owner.start_time)
        first, *ancestors = self._verify_slot_owners(owner, request.run, repository, save_lineage=True)
        key = VerifyRunSlot(repository, first).key
        self.remote_verify_slots[attempt] = RemoteVerifyLineage(frozenset(
            VerifyRunSlot(repository, candidate).key for candidate in (first, *ancestors))) if ancestors else key
        if (slot := self.verify_run_slots.get(key)) is not None:
            self._release_unused_verify_slot(slot)

    def _match_remote_verify_slot(self, slot: VerifyRunSlot) -> None:
        key = slot.key
        for attempt, saved in self.remote_verify_slots.items():
            if (isinstance(saved, RemoteVerifyLineage) and key in saved.slot_keys
                    and self._remote_verify_step_active(attempt)):
                self.remote_verify_slots[attempt] = key

    def _remote_verify_step_active(self, attempt: str) -> bool:
        saved = self.assignments.get(attempt)
        return (saved is not None and self.current_assignments.get(saved.assignment.episode) == attempt
                and isinstance(saved.terminal_report, placement.NoTerminalReport))

    def _release_unused_verify_slot(self, slot: VerifyRunSlot) -> None:
        if self._verify_slot_in_use(slot):
            return
        if (any((slot.key in saved.slot_keys if isinstance(saved, RemoteVerifyLineage) else saved == slot.key)
                and self._remote_verify_step_active(attempt) for attempt, saved in self.remote_verify_slots.items())
                or not owner_may_be_live(self.proc.owner_start(slot.owner.pid), slot.owner.start_time)):
            del self.verify_run_slots[slot.key]

    def _placement_can_use_natedev(self, request: wire.PlacementRequest) -> bool:
        """A fixed exclusion closes natedev to the step. A busy target or a full lane does not."""
        from scripts.aws_target.hana_placement_adapter import gpu_local_lint

        candidates = self.placement_eligibility.get(request.episode, request.constraints.candidates)
        if any(candidate.destination.provider == "local" and not isinstance(candidate.eligibility, placement.FixedExclusion)
               for candidate in candidates):
            return True
        # Hana GPU mend and Clippy repair run on natedev after their AWS claim.
        kind = request.constraints.command_kind
        return (any(is_hana_gpu_destination(candidate.destination) for candidate in candidates)
                and gpu_local_lint(kind if isinstance(kind, str) else "", request.constraints.command) is not None)

    def _release_natedev_of_remote_waits(self) -> None:
        """Take natedev back from a run whose waiting steps can all run only on another machine (List 5996).

        The run gives back its verify run slot and its planned memory hold. A later natedev step of the run takes
        both again with its local grant, in the usual order.
        """
        if not self.verify_run_slots and not self.slots:
            return
        remote: list[tuple[wire.PlacementRequest | wire.AdmitRequest, str]] = []
        local: list[tuple[wire.PlacementRequest | wire.AdmitRequest, str]] = [
            (waiting.request, waiting.row.get("repository_name", "")) for episode, waiting in self.waiters.items()
            if episode not in self.placement_requests and isinstance(waiting.request, wire.AdmitRequest)
            and isinstance(waiting.request.place, wire.LocalPlace)]
        for request in self.placement_requests.values():
            # A speculative copy repeats a step of the run, so it is not a step of its own.
            if (request.owner.host == self.host and not isinstance(request.purpose, placement.SpeculativeCopy)
                    and self._placement_waiting(request)):
                step = (request, profile_repository_name(request.profile))
                (local if self._placement_can_use_natedev(request) else remote).append(step)
        if not remote:
            return

        def slot_key(request: wire.PlacementRequest | wire.AdmitRequest, repository: str) -> str:
            owner = wire.Owner(request.owner.pid, request.owner.start_time)
            first, = self._verify_slot_owners(owner, request.run, repository)
            return VerifyRunSlot(repository, first).key

        local_runs = {request.run for request, _ in local}
        for request, _ in remote:
            if request.run not in local_runs:
                self._end_plan_slots(request.run, request.plan)
        released = {slot_key(request, repository) for request, repository in remote} & self.verify_run_slots.keys()
        if released:
            released -= {slot_key(request, repository) for request, repository in local}
        for key in released:
            if not self._verify_slot_in_use(self.verify_run_slots[key]):
                del self.verify_run_slots[key]

    def _verify_slot_requests(self, inputs: records.QueueInputs, limits: records.RepositoryRunLimits
                              ) -> dict[str, VerifyRunSlot]:
        slots: dict[str, VerifyRunSlot] = {}
        ordered_owners = inputs.ordered_owners()
        for waiting in self.waiters.values():
            row, request = waiting.row, waiting.request
            owner = records.waiter_owner(row)
            if (owner not in ordered_owners or not isinstance(request, wire.AdmitRequest)
                    or not isinstance(request.place, wire.LocalPlace) or not follows_run_limit(limits, self.host, row)):
                continue
            if limits.exempt_unit and (row.get("unit") == limits.exempt_unit or owner in inputs.run_limit_exempt_owners):
                continue
            repository = row.get("repository_name", "")
            if "verify" not in row and not any(slot.repository == repository for slot in self.verify_run_slots.values()):
                continue
            slot_owner, = self._verify_slot_owners(request.owner, request.run, repository)
            slot = VerifyRunSlot(repository, slot_owner)
            # A Cargo command takes no slot of its own. Below a Verify run it uses the slot of that run (List 6096).
            if "verify" in row or slot.key in self.verify_run_slots:
                slots[owner] = slot
        return slots

    def _user_command_owners(self, rows: Iterable[records.Waiter]) -> frozenset[str]:
        """Find the waiting commands that the user started. Read the processes of each command one time."""
        owners = {records.waiter_owner(row): wire.Owner(row["pid"], row["start_time"]) for row in rows}
        self.user_commands = {key: self.user_commands[key] if key in self.user_commands else self.user_command(owner)
                              for key, owner in owners.items()}
        return frozenset(key for key, by_user in self.user_commands.items() if by_user)

    def _claim_slots(self, ordered: list[tuple[Path, records.RankedWaiter]]) -> None:
        held = self._held_owners()
        for waiting in self.waiters.values():
            # A held waiter gives back its slot, so the slot can expire during the hold.
            if records.waiter_owner(waiting.row) in held and isinstance(waiting.continuation_claim, records.ContinuationSlot):
                self._free_claim(records.waiter_owner(waiting.row))
                waiting.continuation_claim = NoContinuationClaim()
        claimed = {slot.owner for slot in self.slots.values() if isinstance(slot, records.ContinuationSlot)}
        waiters = {records.waiter_owner(item.row): item for item in self.waiters.values()}
        for _, row in ordered:
            owner = records.waiter_owner(row)
            waiting = waiters.get(owner)
            if waiting is None or owner in held or not gate.can_use_natedev(row):
                continue
            request = waiting.request
            saved = self.assignments.get(self.current_assignments.get(request.episode, ""))
            if saved is not None and isinstance(saved.remote_start_hold, records.RemoteStartHold):
                continue
            placement_request = self.placement_requests.get(request.episode)
            if placement_request is not None and not isinstance(self._local_placement_eligibility(placement_request),
                                                                (placement.AllowedHost, placement.EvidenceNeeded)):
                continue
            if (not isinstance(request, wire.AdmitRequest) or not isinstance(request.run, wire.RunIdentity)
                    or (request.profile.step == "doc" and isinstance(request.plan, records.NoStepPlan))):
                continue
            if owner in claimed or isinstance(gate.waiter_state(waiting.row), records.TokenWaitingWaiter):
                continue
            candidates = [(key, slot) for key, slot in self.slots.items()
                          if isinstance(slot, records.BetweenStepsSlot) and slot.run.pid == request.run.pid
                          and slot.run.start_time == request.run.start_time
                          and (isinstance(lifetime := slot.lifetime, records.TimedHold)
                               or isinstance(request.plan, records.StepPlan) and request.plan.number >= lifetime.plan.number
                               or isinstance(request.plan, records.NoStepPlan) and slot.first_step_handoff)]
            if not candidates:
                continue
            key, slot = min(candidates, key=lambda item: (item[1].order_time, item[0]))
            claim = records.ContinuationSlot(slot, owner)
            self.slots[key] = claim
            waiting.continuation_claim = claim
            claimed.add(owner)

    def _gpu_claim_holders(self, owners: set[wire.Owner]) -> dict[wire.Owner, HanaGpuNextestTransport]:
        """Find the AWS settings for each local process that holds a live Hana GPU claim."""
        from scripts.aws_target.hana_placement_adapter import gpu_claim_is_held

        holders: dict[wire.Owner, HanaGpuNextestTransport] = {}
        for attempt in self.current_assignments.values():
            saved = self.assignments.get(attempt)
            if saved is None or not is_hana_gpu_destination(saved.assignment.destination):
                continue
            holder = saved.holder
            if not isinstance(holder, placement.ClaimHolderIdentity) or holder.host != self.host:
                continue
            owner = wire.Owner(holder.pid, holder.start_time)
            if (owner in owners and isinstance(saved.state, placement.CurrentAssignment)
                    and isinstance(saved.permission, placement.PermissionConsumed)
                    and isinstance(saved.terminal_report, placement.NoTerminalReport)
                    and self._live(owner) and isinstance(transport := self._ssh_transport(saved), HanaGpuNextestTransport)
                    and gpu_claim_is_held(saved.assignment, holder)):
                holders[owner] = transport
        return holders

    def _mark_gpu_claims(self) -> None:
        """Mark each step whose process holds a live Hana GPU claim."""
        owners = {waiting.request.owner for waiting in self.waiters.values()
                  if isinstance(waiting.request, wire.AdmitRequest) and isinstance(waiting.request.place, wire.LocalPlace)}
        holders = self._gpu_claim_holders(owners) if owners else {}
        for waiting in tuple(self.waiters.values()):
            request = waiting.request
            transport = (holders.get(request.owner)
                      if isinstance(request, wire.AdmitRequest) and isinstance(request.place, wire.LocalPlace) else None)
            if transport is None:
                _ = waiting.row.pop("gpu_claim", None)
                continue
            try:
                registry = _provider_configuration().read("build_targets")
                if target_config.target_enabled(registry, "hana-gpu"):
                    waiting.row["gpu_claim"] = "hana-gpu"
                    continue
                refusal = wire.Refused(placement.CLOUD_GATE_OFF_REASON)
            except conf.Unusable as error:
                refusal = wire.Refused(str(error))
            self.ledger[request.episode] = ReplayEntry(refusal, self.clock.now())
            self._end_move(waiting)
            self._remove_waiter(waiting, refusal, claim_disposition=WaiterClaimDisposition.RETURN)

    def _held_owners(self) -> set[str]:
        return {records.waiter_owner(self.waiters[episode].row) for episode in self.local_holds if episode in self.waiters}

    def _run_place(self, request: wire.AdmitRequest | wire.LaunchRequest, row: records.Waiter,
                   machines: tuple[str, ...]) -> None:
        if isinstance(request, wire.AdmitRequest) and isinstance(request.place, wire.CloudPlace):
            return
        if not isinstance(request, wire.AdmitRequest) or not isinstance(request.run, wire.RunIdentity):
            return
        run = request.run
        key = records.run_owner(run.pid, run.start_time)
        current = self.run_places.get(key)
        if current is not None:
            line = current.unit_place
            if isinstance(line, status_wire.UnitPlace) and not set(machines) <= set(line.machines):
                named = tuple(dict.fromkeys((*line.machines, *machines)))
                line = replace(line, machines=named)
            item = row.get("item", current.item)
            if line is not current.unit_place or item != current.item:
                self.run_places[key] = replace(current, unit_place=line, item=item)
        elif self._run_alive(run):
            new = wire.RunPlace(run, row["since"], request.owner, request.identity.unit,
                                session_id=request.identity.session_id, folder=request.identity.folder,
                                item=row.get("item"), number=process_run_number(run.pid, self.proc.path))
            job = records.run_job_name(request.identity.job, request.identity.verify)
            self.run_places[key] = self._take_place(new, row, profile_repository_name(request.profile), job, machines,
                                                    request.identity.replaces)

    def _take_place(self, new: wire.RunPlace, row: records.Waiter, repository: str, job: str,
                    machines: tuple[str, ...], replaces: tuple[status_wire.NamedRun, ...]) -> wire.RunPlace:
        """Rules 13 and 20: a new run takes the oldest place of the runs it replaces and the held place of its key.

        A new run with no --replace waits beside the other runs of its unit (List 590).
        A run with no job, such as a plain Cargo step, takes only the places that its --replace names.
        """
        config = self.last_usable_configuration
        exempt = config.policy.repository_runs.exempt_unit if isinstance(config, records.MemoryConfig) else ""
        if not new.unit or not repository or not (job or replaces) or new.unit == exempt:
            return new
        waiting = [(place, line) for place, line in self._unit_waiting_runs(new.unit, repository)
                   if place.run in replaces or place.number in replaces]
        key = (new.unit, repository, records.place_kind(job))
        held = [kept for kept in self.held_places
                if (kept.unit, kept.repository, records.place_kind(kept.job)) == key]
        if waiting and self.queue_pins:
            self._inherit_wait_move(new.first_owner, row, {place.run for place, _ in waiting})
        for kept in held:
            # The new wait stands where the kept place stood, a moved place included (List 835).
            self._hand_queue_id(records.kept_id(kept), row.get("move_id", ""))
        self.held_places = tuple(kept for kept in self.held_places if kept not in held)
        took_place: status_wire.TookPlace = "failed" if held else "waiting" if waiting else ""
        line = status_wire.UnitPlace(repository, job, machines,
            replaces=max((0, *(line.replaces for _, line in waiting), *(kept.replaces for kept in held))),
            took_place=took_place)
        for place, older in waiting:
            self.run_places[records.run_owner(place.run.pid, place.run.start_time)] = replace(
                place, unit_place=replace(older, replaced_by=new.run))
            self._end_replaced_run(place.run)
        since = min((new.since, *(place.since for place, _ in waiting), *(kept.since for kept in held)))
        return replace(new, since=since, unit_place=line)

    def _inherit_wait_move(self, owner: wire.Owner, row: records.Waiter, runs: set[wire.RunIdentity]) -> None:
        """Transfer the move ID before cleanup can remove a pin that uses it."""
        moved = {pin.row_id for pin in self.queue_pins}
        anchors = {pin.anchor.row_id for pin in self.queue_pins if isinstance(pin.anchor, QueueRowAnchor)}
        linked = (moved | anchors) - self.lost_move_ids
        # A row with its own move takes precedence over an anchor for another row.
        old = min((place for place in self.places.values() if isinstance(place.run, wire.RunIdentity)
                   and place.run in runs and place.move_id in linked),
                  key=lambda place: (place.move_id not in moved, place.since, place.owner.pid), default=None)
        if old is None:
            return
        key = _place_key(owner, row["since"])
        new = self.places[key]
        self._depart_queue_id(new.move_id)
        self.places[_place_key(old.owner, old.since)] = replace(old, move_id="")
        if (waiting := self.waiters.get(old.episode)) is not None:
            _ = waiting.row.pop("move_id", None)
        # The replacement takes the note and pin. The refusal belongs to the previous run.
        self.moves = replace(self.moves, refusals=tuple(
            item for item in self.moves.refusals if item.step_key != old.move_id))
        row["move_id"] = old.move_id
        self.places[key] = replace(new, move_id=old.move_id)

    def _waiting_runs(self, unit: str, repository: str,
                      job: str) -> list[tuple[wire.RunPlace, status_wire.UnitPlace]]:
        """Each live run of the key that has no grant and no newer run in its place."""
        return [(place, line) for place, line in self._unit_waiting_runs(unit, repository)
                if records.place_kind(line.job) == records.place_kind(job)]

    def _unit_waiting_runs(self, unit: str, repository: str) -> list[tuple[wire.RunPlace, status_wire.UnitPlace]]:
        """Each live run of the unit and repository, of any job, that has no grant and no newer run in its place."""
        return [(run.place, run.line) for run in self._unit_runs(unit)
                if run.line.repository == repository and not run.has_grant]

    def _unit_runs(self, unit: str) -> list[UnitRun]:
        """Each live run of the unit that has no newer run in its place."""
        assigned = {request.run for request in self.placement_requests.values()
                    if request.episode in self.current_assignments}
        working = {record.run for record in self.reservations.values()} | {request.run for request in self._placed_requests()}
        return [UnitRun(place, line, line.reservations > 0 or place.run in assigned, place.run in working)
                for place in self.run_places.values()
                if place.unit == unit and isinstance(line := place.unit_place, status_wire.UnitPlace)
                and isinstance(line.replaced_by, status_wire.NotReplaced)
                and self._live(wire.Owner(place.run.pid, place.run.start_time))]

    def _placed_requests(self) -> list[wire.PlacementRequest]:
        """The requests that hold a grant or a machine now."""
        # An attempt that is no longer the current one can still hold its Mac Linux guest or its AWS place.
        holds_machine = {saved.assignment.episode for saved in self.assignments.values()
                         if _holds_consumed_guest_slot(saved) or _holds_scaler_slot(saved)}
        return [request for request in self.placement_requests.values()
                if request.episode in self.current_assignments or request.episode in holds_machine]

    @staticmethod
    def _named_runs(named: status_wire.NamedRun, runs: list[UnitRun]) -> list[UnitRun]:
        """The runs that --replace or withdraw names. The runs of one detached command share its number."""
        return [run for run in runs if named in (run.place.run, run.place.number)]

    def _named_waiting_runs(self, named: status_wire.NamedRun, runs: list[UnitRun]) -> list[UnitRun] | NamedRunHasGrant:
        """The runs that --replace names. When one of them had a grant, the number names a started command."""
        matches = self._named_runs(named, runs)
        return NamedRunHasGrant() if any(run.has_grant for run in matches) else matches

    def _replace_option_refusal(self, run: wire.RunIdentity | wire.NoRun, identity: wire.Identity,
                      repository: str) -> wire.Refused | None:
        """--replace names only waiting runs of the caller's unit and repository; else the new run never enters (List 590)."""
        if not identity.replaces:
            return None
        if not isinstance(run, wire.RunIdentity):
            return wire.Refused("--replace needs a build run; this step names none, so it did not enter the line")
        if records.run_owner(run.pid, run.start_time) in self.run_places:
            return None
        runs = self._unit_runs(identity.unit)
        matches = {named: self._named_waiting_runs(named, runs) for named in identity.replaces}
        counts = {named: sum(other.line.repository == repository for other in found)
                  for named, found in matches.items() if not isinstance(found, NamedRunHasGrant)}
        line = f"of unit {identity.unit or '(none)'} in {repository}"
        for wrong, what in (([named for named in matches if named not in counts], "a command that has a grant"),
                            ([named for named in counts if counts[named] == 0], f"no waiting run {line}"),
                            ([named for named in counts if counts[named] > 1], f"more than one waiting run {line}")):
            if wrong:
                names = ", ".join(status_wire.named_run_text(named) for named in wrong)
                return wire.Refused(f"--replace {names} names {what}; this run did not enter the line")
        return None

    def _replaced_refusal(self, run: wire.RunIdentity) -> wire.Refused:
        """A withdrawn run names itself as the run that took its place (List 590)."""
        place = self.run_places.get(records.run_owner(run.pid, run.start_time))
        withdrawn = place is not None and (place.withdrawn or (
            isinstance(line := place.unit_place, status_wire.UnitPlace) and line.replaced_by == run))
        return wire.Refused(status_wire.WITHDRAWN_REASON if withdrawn else status_wire.REPLACED_REASON)

    def _withdraw_run(self, request: wire.RunWithdrawRequest) -> list[wire.Reply]:
        """Remove a run that waits, also between two steps, or a kept place of the caller's unit."""
        key = "run-withdraw:" + request.request_id
        previous = self.ledger.get(key)
        if previous is not None:
            return [previous.reply]
        named, unit = request.run, request.unit
        name = status_wire.named_run_text(named)
        kept = [place for place in self.held_places if unit and place.unit == unit
                and (place.number == named if isinstance(named, RunNumber)
                     else place.failed_run == records.run_owner(named.pid, named.start_time))]
        waiting = self._named_runs(named, self._unit_runs(unit))
        plain, runs = self._plain_steps(named, unit)
        found = bool(kept or waiting or plain or runs)
        working = wire.Refused(f"run {name} works now or has ended; withdraw takes only a waiting run")
        if (any(run.works_now for run in waiting)
                or found and isinstance(named, RunNumber) and self._command_works(named, runs)):
            return self._mutation_reply(key, working)
        if not found:
            known = any(unit and place.unit == unit and named in (place.run, place.number)
                        for place in self.run_places.values())
            return self._mutation_reply(key, working if known else wire.Refused(
                f"run {name} is not a run of unit {unit or '(none)'} in the line"))
        # The number names the command, so each of its runs and kept places leaves.
        for withdrawn in waiting:
            run = withdrawn.place.run
            self.run_places[records.run_owner(run.pid, run.start_time)] = replace(
                withdrawn.place, unit_place=replace(withdrawn.line, replaced_by=run))
            self._end_replaced_run(run)
            print(f"memory admission: unit {request.unit} withdrew waiting run {name}", file=sys.stderr, flush=True)
        for run in runs:
            owner = records.run_owner(run.pid, run.start_time)
            self.run_places[owner] = replace(self.run_places[owner], withdrawn=True)
            self._end_replaced_run(run)
        if plain or runs:
            self._refuse_steps(plain, wire.Refused(status_wire.WITHDRAWN_REASON))
            print(f"memory admission: unit {request.unit} withdrew waiting step of run {name}", file=sys.stderr, flush=True)
        for place in kept:
            self._remove_kept_place(place, unit, f"queue_place.py withdraw {name}")
        self.pass_stale = True
        self._schedule_pass()
        return self._mutation_reply(key, wire.Ok())

    def _plain_steps(self, named: status_wire.NamedRun, unit: str) -> tuple[set[str], set[wire.RunIdentity]]:
        """Find open steps and live runs outside the unit line, including runs between steps."""
        if not unit or not isinstance(named, RunNumber):
            return set(), set()
        runs = {place.run for place in self.run_places.values()
                if place.unit == unit and place.number == named and not place.withdrawn
                and isinstance(place.unit_place, status_wire.OutsideUnitRules) and self._run_alive(place.run)}
        episodes: set[str] = set()
        requests = [*self.placement_requests.values(), *(waiting.request for waiting in self.waiters.values())]
        for request in requests:
            if request.identity.unit != unit or process_run_number(request.owner.pid, self.proc.path) != named:
                continue
            if not isinstance(request, wire.LaunchRequest) and isinstance(run := request.run, wire.RunIdentity):
                place = self.run_places.get(records.run_owner(run.pid, run.start_time))
                # A plain run can wait in the scope of another command. Then only this step leaves.
                if place is not None and (run in runs or place.withdrawn or isinstance(place.unit_place, status_wire.UnitPlace)):
                    continue
            episodes.add(request.episode)
        return episodes, runs

    def _command_works(self, number: RunNumber, runs: set[wire.RunIdentity]) -> bool:
        """A process of the command holds a grant or a machine now. This includes a step that has no place in the line of its unit."""
        return any(step.run in runs or process_run_number(step.owner.pid, self.proc.path) == number
                   for step in (*self.reservations.values(), *self._placed_requests()))

    def _replaced(self, run: wire.RunIdentity | wire.NoRun) -> bool:
        if not isinstance(run, wire.RunIdentity):
            return False
        place = self.run_places.get(records.run_owner(run.pid, run.start_time))
        return place is not None and (place.withdrawn or (
            isinstance(line := place.unit_place, status_wire.UnitPlace) and isinstance(line.replaced_by, wire.RunIdentity)))

    def _end_replaced_run(self, run: wire.RunIdentity) -> None:
        """Answer each open request of a replaced run, take its steps out of the line and free its memory between steps."""
        self._schedule_pass()
        refused = self._replaced_refusal(run)
        episodes = {episode for episode, request in self.placement_requests.items() if request.run == run}
        for episode, waiting in tuple(self.waiters.items()):
            if isinstance(waiting.request, wire.AdmitRequest) and waiting.request.run == run:
                episodes.add(episode)
        self._refuse_steps(episodes, refused)
        # After a restart a direct waiter can still have a place before it reconnects.
        for place in self.places.values():
            if place.run == run and place.move_id:
                self._clear_wait_rank(place.owner, place.since, place.episode)
        for key, slot in tuple(self.slots.items()):
            if gate.between_steps(slot).run == _live_run(run):
                del self.slots[key]
        for key, slot in tuple(self.verify_run_slots.items()):
            if slot.owner == wire.Owner(run.pid, run.start_time) and not self._verify_slot_in_use(slot):
                del self.verify_run_slots[key]

    def _refuse_steps(self, episodes: set[str], refused: wire.Refused) -> None:
        """Answer these open requests with the refusal and take them out of the line."""
        for episode in episodes:
            submitted = self.placement_requests.pop(episode, None)
            if submitted is not None:
                key = self._placement_replacement_key(episode, submitted.owner)
                self.placement_replacements[key] = ReplayEntry(refused, self.clock.now())
                _ = self.placement_request_digests.pop(episode, None)
                _ = self.pinned_episodes.pop(episode, None)
                _ = self.placement_received_at.pop(episode, None)
                _ = self.placement_heard_at.pop(episode, None)
                self._end_placement_rank(submitted)
            waiting = self.waiters.get(episode)
            if waiting is not None:
                self._end_move(waiting)
                self.ledger[episode] = ReplayEntry(refused, self.clock.now())
                self._remove_waiter(waiting, refused)
        parked = [item for item in self.parked_placements if item.request.episode in episodes]
        self.parked_placements = [item for item in self.parked_placements if item not in parked]
        for item in parked:
            self._send(item.connection, refused)

    @staticmethod
    def _placement_replacement_key(episode: str, owner: placement.SubmittingOwner) -> str:
        return "placement-replaced:" + json.dumps((episode, owner.host, owner.pid, owner.start_time))

    def _granted(self, run: wire.RunIdentity | wire.NoRun, step: RunStep) -> None:
        """Count a grant of the run. A new grant of its first step does not count again.

        The caller can give a grant back before its command runs and then wait again for the same step.
        The status of that give-back is not the result of the step, so the new grant clears it.
        """
        if not isinstance(run, wire.RunIdentity):
            return
        key = records.run_owner(run.pid, run.start_time)
        place = self.run_places.get(key)
        if place is None or not isinstance(line := place.unit_place, status_wire.UnitPlace):
            return
        if line.reservations == 0:
            line = replace(line, reservations=1, first_step=step.key)
        elif step.key == line.first_step:
            line = replace(line, first_status=status_wire.NO_FIRST_STATUS)
        else:
            line = replace(line, reservations=line.reservations + 1)
        if step.key == line.failed_step:
            line = replace(line, failed_step="")
        if step.tests:
            line = replace(line, tests_started=True)
        self.run_places[key] = replace(place, unit_place=line)

    def _released(self, run: wire.RunIdentity | wire.NoRun, step: RunStep, status: int) -> None:
        """Keep the status of the first step while it is the only step of the run.

        Also keep the latest step that failed before the tests started. A failed test step keeps no place.
        """
        if not isinstance(run, wire.RunIdentity):
            return
        key = records.run_owner(run.pid, run.start_time)
        place = self.run_places.get(key)
        if place is None or not isinstance(line := place.unit_place, status_wire.UnitPlace):
            return
        if (line.reservations == 1 and line.first_step == step.key
                and isinstance(line.first_status, status_wire.NoFirstStatus)):
            line = replace(line, first_status=status)
        if status != 0 and not step.tests and not line.tests_started:
            line = replace(line, failed_step=step.key)
        self.run_places[key] = replace(place, unit_place=line)

    def _handed_off(self, run: wire.RunIdentity | wire.NoRun, step: RunStep) -> None:
        """A grant that only held the place until the command sent its own first step is not a step.

        The caller does not call _released for a handoff, so its status is not the result of a step.
        """
        if not isinstance(run, wire.RunIdentity):
            return
        key = records.run_owner(run.pid, run.start_time)
        place = self.run_places.get(key)
        # Only a handoff before any other step is known: copies.py starts a new run for each command.
        if (place is not None and isinstance(line := place.unit_place, status_wire.UnitPlace)
                and line.reservations == 1 and line.first_step == step.key):
            self.run_places[key] = replace(place, unit_place=replace(line, reservations=0, first_step="",
                first_status=status_wire.NO_FIRST_STATUS, tests_started=False))

    def _copy_passed(self, run: wire.RunIdentity | wire.NoRun) -> None:
        """A passed copy is the result of its step.

        The copy watch then stops the local step, so the status of that local release is not the result.
        A copy has its own owner and arrival time, so it cannot name its step. A copy runs only while
        its local step holds a grant, so in a run of one step it is a copy of that step.
        The copy watch copies only a test step (cargo nextest), so its local release never sets failed_step.
        """
        if not isinstance(run, wire.RunIdentity):
            return
        key = records.run_owner(run.pid, run.start_time)
        place = self.run_places.get(key)
        if (place is not None and isinstance(line := place.unit_place, status_wire.UnitPlace)
                and line.reservations == 1):
            self.run_places[key] = replace(place, unit_place=replace(line, first_status=0))

    def _keep_place(self, ended: wire.RunPlace, now: float) -> None:
        """Rule 20: keep the place of a run that failed before its tests, or failed or ended with no result in its only step.

        A run with no job keeps no place: its place has no job kind that a newer run can match.
        """
        line = ended.unit_place
        rules = self.last_usable_configuration
        if (not isinstance(line, status_wire.UnitPlace) or not line.job or not isinstance(rules, records.MemoryConfig)
                or not isinstance(limits := rules.replace_after_fail, records.ReplaceAfterFail)
                or isinstance(line.replaced_by, wire.RunIdentity) or line.replaces >= limits.max_times
                or not (line.failed_step or (line.reservations == 1 and line.first_status != 0))):
            return
        replaces = line.replaces + 1
        # Only the oldest waiting run of the key takes the failed place; the others keep their own (List 590).
        waiting = sorted(self._waiting_runs(ended.unit, line.repository, line.job), key=lambda item: item[0].since)[:1]
        for place, older in waiting:
            self.run_places[records.run_owner(place.run.pid, place.run.start_time)] = replace(
                place, since=min(place.since, ended.since),
                unit_place=replace(older, replaces=max(older.replaces, replaces), took_place="failed"))
        if waiting:
            return
        key = (ended.unit, line.repository, records.place_kind(line.job))
        same = [kept for kept in self.held_places
                if (kept.unit, kept.repository, records.place_kind(kept.job)) == key]
        end: records.HeldPlaceEnd = ("no_result" if not line.failed_step
            and isinstance(line.first_status, status_wire.NoFirstStatus) else "failed")
        step_key = (line.failed_step or line.first_step) if end == "failed" else ""
        failed_step = step_key.split("\t", 2)[1] if "\t" in step_key else step_key
        kept_ids = [records.kept_id(kept) for kept in same]
        move_id = kept_ids[0] if kept_ids else uuid.uuid4().hex
        for other in kept_ids[1:]:
            self._depart_queue_id(other)
        held = records.HeldPlace(ended.unit, line.repository, line.job,
            min((ended.since, *(kept.since for kept in same))), now, now + limits.time_limit_seconds,
            records.run_owner(ended.run.pid, ended.run.start_time),
            line.machines, max((replaces, *(kept.replaces for kept in same))), end, failed_step=failed_step,
            move_id=move_id, session_id=ended.session_id, folder=ended.folder, number=ended.number)
        self.held_places = (*(kept for kept in self.held_places if kept not in same), held)

    def _end_held_places(self, now: float) -> None:
        """A held place that no new run took ends at its time limit."""
        ended = [held for held in self.held_places if held.ends_at <= now]
        if not ended:
            return
        for held in ended:
            self._depart_queue_id(records.kept_id(held))
        self.held_places = tuple(held for held in self.held_places if held not in ended)
        for held in ended:
            self._record_held_place_end(held, now, {})

    def _record_held_place_end(self, held: records.HeldPlace, now: float, killed: dict[str, object]) -> None:
        gate.append_queue_time(self.state_dir, {"kind": "held_place_ended", "unit": held.unit,
            "repository": held.repository, "job": held.job, "since": held.since, "failed_at": held.failed_at,
            "ends_at": held.ends_at, "failed_run": held.failed_run,
            "ended": held.ended, **killed}, now)

    def _end_kept_place(self, request: wire.KeptPlaceEndRequest) -> list[wire.Reply]:
        """A Kill on the Builds page ends one kept place and records the actor and the words (List 1010)."""
        key = "kept-place-end:" + request.request_id
        previous = self.ledger.get(key)
        if previous is not None:
            return [previous.reply]
        actor, words = request.actor.strip(), request.words.strip()
        if not actor or not words:
            return self._mutation_reply(key, wire.Refused("an actor and words are required; the kept place stays"))
        held = next((place for place in self.held_places if records.kept_id(place) == request.kept_id), None)
        if held is None:
            return self._mutation_reply(key, wire.Refused("the kept place is gone"))
        self._remove_kept_place(held, actor, words)
        return self._mutation_reply(key, wire.Ok())

    def _remove_kept_place(self, held: records.HeldPlace, actor: str, words: str) -> None:
        self._depart_queue_id(records.kept_id(held))
        self.held_places = tuple(place for place in self.held_places if place is not held)
        self._record_held_place_end(held, self.clock.now(), {"killed_by": actor, "words": words})
        self.pass_stale = True
        self._schedule_pass()

    def _order_since(self, since: float, run: wire.RunIdentity | wire.NoRun, job_start: records.CiJobStart) -> float:
        """Rank a step at the earliest of its arrival, the first step of its run, and the start of its CI job."""
        since = records.job_order_since(since, job_start)
        if isinstance(run, wire.RunIdentity):
            place = self.run_places.get(records.run_owner(run.pid, run.start_time))
            if place is not None:
                return min(place.since, since)
        return since

    def _known_owner(self, owner: wire.Owner) -> bool:
        return (any(isinstance(watch, OwnerWatch) and watch.owner == owner for watch in self.watchers.values())
                or any(place.owner == owner for place in self.places.values())
                or any(waiter.request.owner == owner for waiter in self.waiters.values()))

    def _confirm_omitted_owner(self, pid: int, evidence: SystemEvidence) -> OwnerStartReading:
        if self.owner_confirmation_reading is not evidence.reading_identity:
            self.owner_confirmation_reading = evidence.reading_identity
            self.owner_confirmations.clear()
        if pid not in self.owner_confirmations:
            self.owner_confirmations[pid] = self.proc.owner_start(pid)
        return self.owner_confirmations[pid]

    def _live(self, owner: wire.Owner) -> bool:
        if isinstance(self.system_reader, NoSystemReader):
            reading = self.proc.owner_start(owner.pid)
            if isinstance(reading, OwnerProcessUnreadable):
                return self._known_owner(owner)
            return reading == LiveOwnerIdentity(owner.start_time)
        evidence = self.system_reader.latest
        identity = evidence.processes.get(owner.pid)
        if identity is not None:
            return identity.start == owner.start_time
        return self._known_owner(owner) and owner_may_be_live(
            self._confirm_omitted_owner(owner.pid, evidence), owner.start_time)

    def _account(self, owner: wire.Owner | placement.SubmittingOwner | wire.RunIdentity
                 ) -> int | OwnerProcessGone | OwnerProcessUnreadable:
        if not isinstance(self.system_reader, NoSystemReader):
            evidence = self.system_reader.latest
            if owner.pid not in evidence.processes:
                if not self._known_owner(wire.Owner(owner.pid, owner.start_time)):
                    return OwnerProcessUnreadable("the owner is missing from the process reading")
                reading = self._confirm_omitted_owner(owner.pid, evidence)
                if isinstance(reading, (OwnerProcessGone, OwnerProcessUnreadable)):
                    return reading
                if reading.start_time != owner.start_time:
                    return OwnerProcessGone()
        return process_uid(owner.pid, self.proc.path)

    def _run_alive(self, run: wire.RunIdentity | LiveBuildRun) -> bool:
        return self._live(wire.Owner(run.pid, run.start_time))

    def _prune_places(self, owner_exit: OwnerWatch | None = None) -> None:
        if owner_exit is not None:
            self._prune_verify_run_slots(owner_exit)
        for key, place in list(self.places.items()):
            ended = owner_exit is not None and owner_exit.owner == place.owner
            if (ended or not self._live(place.owner)) and not any(
                    record.owner == place.owner for record in self.reservations.values()):
                self._record_left(place.episode, place.queue_identity, "owner_gone", place.landing_merge)
                self._clear_wait_rank(place.owner, place.since, place.episode)
                del self.places[key]
        self.persist()

    def _killed_peak(self, run: wire.RunIdentity | wire.NoRun) -> int:
        """Read the peak of the run's step that a memory stop killed, from the slot the run holds (List 888)."""
        if not isinstance(run, wire.RunIdentity):
            return 0
        return max((held.ended_peak for held in map(gate.between_steps, self.slots.values())
                    if held.run.pid == run.pid and held.run.start_time == run.start_time), default=0)

    def _row(self, request: wire.AdmitRequest | wire.LaunchRequest, place: WaiterPlace | records.NoWaiter, *,
             landing: LandingTest | OrdinaryTest = ORDINARY_TEST) -> records.Waiter:
        profile, identity = request.profile, request.identity
        since = request.since if isinstance(place, records.NoWaiter) else place.since
        row: records.Waiter = {
            "pid": request.owner.pid, "start_time": request.owner.start_time,
            "need": (0 if isinstance(request, wire.AdmitRequest) and isinstance(request.place, wire.CloudPlace)
                     else profile.peak.bytes), "since": since,
            "order_since": since,
            "session_id": identity.session_id, "session_name": identity.name,
            "step": identity.step, "folder": identity.folder, "unit": identity.unit,
            "estimated_at": profile.estimated_at or self.clock.now(),
            "fresh_test": isinstance(request, wire.AdmitRequest) and request.fresh_test,
            "need_source": profile.peak.source, "need_runs": profile.peak.count,
            "need_basis": gate.need_basis_record(profile.peak.basis), "test_scope": profile.scope,
            "repository_name": profile_repository_name(profile),
            "route": request.route if isinstance(request, wire.AdmitRequest) else records.DIRECT_CARGO,
        }
        if isinstance(place, WaiterPlace) and place.episode == request.episode and place.move_id:
            row["move_id"] = place.move_id
        item = place.item if isinstance(place, WaiterPlace) and place.episode == request.episode else None
        row["item"] = item or identity.item or records.MISSING_ITEM
        if isinstance(request, wire.AdmitRequest) and request.memory_kill_retry:
            row["memory_kill_retry"] = True
            row["need"] = max(row["need"], self._killed_peak(request.run))
        if identity.what:
            row["what"] = identity.what
        if isinstance(identity.verify, records.VerifyCall):
            row["verify"] = identity.verify
        if isinstance(landing, LandingTest):
            row["job"] = StepJob("pre-merge-test")
        else:
            record_ordinary_job(row, request, self.proc.path)
        if identity.gate_targets is not None:
            row["gate_targets"] = identity.gate_targets
        if isinstance(identity.run_kind, placement.MergeTestRun):
            # The request keeps the Merge first order. The row needs only its group.
            row["run_kind"] = placement.MERGE_TEST_RUN
        if isinstance(request, ServiceEstimatedAdmission):
            row["ci_runner"] = request.runner
            if isinstance(request.job_start, records.JobStart):
                row["ci_job_start"] = request.job_start
            if isinstance(request.github_run, records.GitHubRun):
                row["github_run"] = request.github_run
        if isinstance(place, WaiterPlace) and not isinstance(place.token_left_at, TokenNotLeft):
            row["token_left_at"] = place.token_left_at
            if isinstance(request, wire.AdmitRequest) and request.token_back_at:
                row["token_back_at"] = request.token_back_at
        if isinstance(profile.repository, records.RepositoryIdentity):
            row["repo_identity"] = profile.repository.key
            row["legacy_name"] = profile.repository.legacy_name
        if isinstance(request, wire.AdmitRequest):
            row["package"] = step_estimator.test_package(list(request.argv))
            row["filters"] = list(step_estimator.test_filters(list(request.argv)))
            if isinstance(request.test_width, records.RequestedTestWidth):
                row["test_threads"] = request.test_width.threads
        return row

    def _advance_build_history(self) -> None:
        self.build_history_generation += 1
        self.persist()

    def _build_estimate_expired(self, request: wire.AdmitRequest | wire.LaunchRequest) -> bool:
        profile = request.profile
        if not isinstance(profile, records.StepProfile) or profile.step != "build":
            return False
        generation = profile.build_history_generation
        if not isinstance(generation, records.BuildHistoryGeneration) or generation.value != self.build_history_generation:
            return True
        shape = build_shape(list(request.argv)).key if isinstance(request, wire.AdmitRequest) else ""
        return any(record.step == "build" and isinstance(record.finalization, dict)
                   and matches_build_estimate(record.repo, record.repo_identity, record.shape, profile, shape)
                   for record in self.reservations.values())

    def _reading_plan(self, config: records.MemoryConfig) -> SystemReadingPlan:
        return SystemReadingPlan(config, tuple(replace(record, queue_waiter=record.queue_waiter.copy())
            for record in self.reservations.values() if isinstance(record.place, wire.LocalPlace)),
            tuple(self.run_places.values()), bool(self._ordered_waiters()))

    def _lifetime(self, record: ReservationRecord) -> gate.StepLifetime:
        if isinstance(record.place, wire.CloudPlace):
            live = self._live(record.owner)
            if isinstance(record.run, wire.RunIdentity):
                live = live and self._run_alive(record.run)
            return gate.LiveOwnerProcess() if live else gate.EndedStep()
        if not isinstance(self.system_reader, NoSystemReader):
            return self.system_reader.latest.lifetimes.get(record.episode, gate.LiveOwnerProcess())
        return self.proc.lifetime(reservation_row(record), self._live(record.owner))

    def _keep_charge_use(self, episode: str, record: ReservationRecord, phase: records.TestPhaseStarted,
                         now: float) -> None:
        """Keep the test-phase charge this pass uses, so the history row shows it."""
        charge = gate.test_phase_charge(phase)
        if isinstance(record.charge_use, dict) and record.charge_use["bytes"] == charge:
            return
        self.reservations[episode] = replace(record, charge_use={"bytes": charge, "selected_at": now,
            "reservation_id": record.reservation_id, "need": gate.test_phase_need_record(phase.need)})
        self.persist()

    def _inputs(self, config: records.MemoryConfig, profile_rank: int, profile_share: int,
                sweep_seconds: float) -> AdmissionPassInputs:
        now = self.clock.now()
        plan = self._reading_plan(config)
        if isinstance(self.system_reader, NoSystemReader):
            def direct_memory(record: ReservationRecord, row: records.Reservation, lifetime: gate.StepLifetime,
                              processes: dict[int, gate.ProcessIdentity], proc: Path) -> records.StepMemory:
                return (records.GoneMemory() if isinstance(lifetime, gate.EndedStep) else
                    self.readings.reservation(Path(record.path), row, datetime.fromtimestamp(now, UTC),
                                              processes, proc, config.policy))
            evidence = read_system(plan, self.readings, self.proc, self.clock, reservation_reader=direct_memory)
        else:
            self.system_reader.raise_failure()
            self.system_reader.update(plan)
            self.reader_waiting = plan.waiting
            evidence = self.system_reader.latest
        self.system_evidence = evidence
        memories: list[tuple[records.Reservation, records.StepMemory]] = []
        for episode, record in list(self.reservations.items()):
            if isinstance(record.place, wire.CloudPlace):
                continue
            if isinstance(record.finalization, dict) or not isinstance(record.ending, NotEnding):
                with retry_cleanup(Path(record.path)):
                    self._end(episode, record.ending)
                if episode not in self.reservations:
                    continue
            row = local_reservation_row(record, evidence)
            if isinstance(record.run, wire.RunIdentity) and not self._run_alive(record.run):
                row["run_origin"] = records.CallerRun(NoLiveBuildRun())
            captured = evidence.reservations.get(episode)
            memory = (reservation_charge(captured, row, now, config.policy) if captured is not None
                      else records.PromisedMemory(record.need))
            if isinstance(memory, records.GoneMemory):
                with retry_cleanup(Path(record.path)):
                    self._end(episode, record.ending if not isinstance(record.ending, NotEnding) else OwnerExited())
                continue
            if isinstance(memory, records.MeasuredMemory) and isinstance(memory.peak_history, records.TestPhaseStarted):
                self._keep_charge_use(episode, record, memory.peak_history, now)
            resolve_reservation_repository(row, record)
            lifetime = evidence.lifetimes.get(episode, gate.LiveOwnerProcess())
            unscoped_direct = (not record.sidecar and episode not in self.placement_requests
                               and episode in evidence.lifetimes)
            if isinstance(lifetime, gate.PopulatedStepScope) or unscoped_direct:
                self._clear_wait_rank(record.owner, record.queue_waiter["since"], episode)
            if record.episode.startswith("uid:") and isinstance(memory, records.MeasuredMemory):
                if isinstance(memory.anonymous, records.AnonymousRunUse):
                    self._sample_runner(record, memory.anonymous.bytes, now)
            memories.append((row, memory))
            self._watch_scope(lifetime, episode)
        for waiting in self.waiters.values():
            if isinstance(waiting.request, wire.AdmitRequest) and isinstance(waiting.request.place, wire.CloudPlace):
                continue
            waiting.row["build_history_current"] = not self._build_estimate_expired(waiting.request)
            request = waiting.request
            if "build_run" not in waiting.row:
                waiting.row["build_run"] = (_live_run(request.run)
                    if isinstance(request, wire.AdmitRequest) and isinstance(request.run, wire.RunIdentity)
                    else evidence.build_run(request.owner.pid))
        pressure = evidence.pressure
        if isinstance(pressure, records.MemoryPressure):
            pressure = gate.pressure_from_readings(pressure.full_avg10, pressure.some_avg10,
                                                  pressure.swap_used_percent, config.policy)
        readings = gate.QueueSnapshotReadings(dict(evidence.processes), {}, evidence.host,
            pressure, self.spacing, list(evidence.compilers), policy=config.policy)
        self._prune_runs()
        ranked = self._ranked_waiters()
        full_order = self._full_queue_order(ranked)
        ordered = self._visible_queue_order(full_order)
        unowned = self._unowned_memory(evidence, [row for row, _memory in memories])
        pending_remote_starts = frozenset(records.waiter_owner(waiting.row)
            for episode, key in self.current_assignments.items()
            if (waiting := self.waiters.get(episode)) is not None
            and isinstance(self.assignments[key].remote_start_hold, records.RemoteStartHold))
        local_owners: set[str] = set()
        local_waits: dict[str, placement.EvidenceNeeded] = {}
        for episode, waiting in self.waiters.items():
            row = waiting.row
            owner = records.waiter_owner(row)
            request = self.placement_requests.get(episode)
            eligibility = placement.AllowedHost() if request is None else self._local_placement_eligibility(request)
            if isinstance(eligibility, placement.EvidenceNeeded):
                local_waits[owner] = eligibility
            if (isinstance(eligibility, (placement.AllowedHost, placement.EvidenceNeeded))
                    or owner in pending_remote_starts and eligibility != placement.TemporaryExclusion("blocked")):
                local_owners.add(owner)
        local_rows = [(path, row) for path, row in ordered if records.waiter_owner(row) in local_owners]
        limits = config.policy.repository_runs
        limited_rows = [row for _, row in local_rows if follows_run_limit(limits, self.host, row)]
        sessions = list(dict.fromkeys(session for row in limited_rows
            if not row.get("unit") and (session := row.get("session_id", ""))))
        labels: Mapping[str, gate.UnitMembership] = gate.session_units(sessions) if sessions else {}
        exempt = frozenset(records.waiter_owner(row) for _, row in local_rows
            if (session := row.get("session_id", "")) in labels
            and gate.queue_unit(row.get("unit", ""), session, labels) == limits.exempt_unit)
        inputs = gate.build_queue_inputs(local_rows, memories, readings, now, unowned)
        inputs = replace(inputs, pending_remote_starts=pending_remote_starts & local_owners, local_waits=local_waits,
                         local_machine=self.host, run_limit_exempt_owners=exempt,
                         user_command_owners=self._user_command_owners(limited_rows),
                         stopped_clients=frozenset(self._stopped_clients(now, config.policy)) & local_owners)
        represented = {(step.run.pid, step.run.start_time) for step in inputs.running
                       if isinstance(step.run, LiveBuildRun)}
        between = tuple(step for step in evidence.between
                        if isinstance(step.run, LiveBuildRun) and (step.run.pid, step.run.start_time) not in represented)
        if between:
            inputs = replace(inputs, running=(*inputs.running, *between))
        if self.clock.monotonic() >= self.next_progress_sweep:
            self.progress_history.prune(now - step_estimator.HISTORY_DAYS * 86400, sweep_seconds)
            self.next_progress_sweep = self.clock.monotonic() + config.running_pass_seconds
        local = self._progress_inputs(self._inputs_with_current_slots(inputs, ordered), dict(evidence.processes),
                                      config.policy, profile_rank, profile_share)
        return AdmissionPassInputs(local, ordered, full_order, ranked)

    def _refresh_direct_landing_tests(self) -> None:
        """Clear a waiting gate's landing status when its land proof ends."""
        for episode, waiting in self.waiters.items():
            if (episode in self.placement_requests or not isinstance(waiting.landing, LandingTest)
                    or not isinstance(waiting.request, wire.AdmitRequest)):
                continue
            land = waiting.landing.land
            identity = process_lineage.ProcessIdentity(land.pid, land.start_time)
            if not isinstance(land_runs.merge_land(self.proc.path, frozenset({identity})), land_runs.NoMergeLand):
                continue
            waiting.landing = ORDINARY_TEST
            record_ordinary_job(waiting.row, waiting.request, self.proc.path)
            self._save_place(waiting.request, waiting.row, landing=ORDINARY_TEST)

    def _unowned_memory(self, evidence: SystemEvidence, rows: list[records.Reservation]
                        ) -> tuple[records.UnownedSliceMemory, ...]:
        owned: set[str] = set()
        scopes: dict[str, str] = {}
        scope_memory: dict[Path, records.MeasuredMemory] = {}
        active = {row.get("reservation_id", "") for row in rows}
        for record in self.reservations.values():
            if isinstance(record.place, wire.CloudPlace) and record.sidecar:
                try:
                    scope = Path(record.sidecar).read_text().strip()
                except (OSError, UnicodeError):
                    scope = ""
                if scope:
                    owned.add(scope)
            captured = evidence.reservations.get(record.episode)
            if captured is not None and captured.scope:
                owned.add(captured.scope)
                scopes[record.reservation_id] = captured.scope
                if record.reservation_id in active and isinstance(captured.memory, records.MeasuredMemory):
                    scope_memory[Path(captured.scope)] = captured.memory
        roots = {row["pid"]: row["start_time"] for row in rows if not scopes.get(row.get("reservation_id", ""))}
        tree_pids = gate.process_tree(roots, dict(evidence.processes))
        result: list[records.UnownedSliceMemory] = []
        for memory in evidence.unowned:
            state = records.recorded_service_state(memory)
            required = not isinstance(state, NotServiceSlice)
            if not required and memory.cgroup in owned:
                continue
            scoped = [scope_memory[scope] for scope in gate.owned_scope_roots(scope_memory, Path(memory.cgroup))] if required else []
            scoped_pids = {pid for reading in scoped if isinstance(reading.anonymous_source, records.ScopeSource)
                           for pid in reading.anonymous_source.members}
            duplicate = [evidence.scope_process_memory[pid]
                         for pid in (evidence.scope_members.get(memory.cgroup, frozenset()) & tree_pids) - scoped_pids
                         if pid in evidence.scope_process_memory]
            use = sum(item.anonymous.bytes if required and isinstance(item.anonymous, records.AnonymousRunUse)
                      else item.bytes for item in duplicate)
            use += sum(item.anonymous.bytes for item in scoped if isinstance(item.anonymous, records.AnonymousRunUse))
            workers = evidence.scope_workers.get(memory.cgroup, frozenset())
            job = (gate.service_job_state(workers, dict(evidence.processes), tree_pids | scoped_pids,
                    [waiting.row for waiting in self.waiters.values()],
                    state.started_at if isinstance(state,
                        (RunningServiceJob, WaitingServiceJob, UnmatchedServiceJob)) else 0.0)
                   if required else state)
            legacy_job = memory.job_state
            if workers and all(gate.process_tree({pid: evidence.processes[pid].start},
                               dict(evidence.processes)).intersection(tree_pids | scoped_pids) for pid in workers):
                legacy_job = IdleService()
            anonymous = gate.swap_backed_use_less(memory.anonymous,
                                                  (item.anonymous for item in (*duplicate, *scoped)))
            result.append(replace(memory, bytes=max(0, memory.bytes - use), anonymous=anonymous,
                                  job_state=legacy_job, service_job_state=job,
                                  swap_bytes=max(0, memory.swap_bytes - sum(item.swap_bytes for item in (*duplicate, *scoped)))))
        return tuple(result)

    def _sample_runner(self, record: ReservationRecord, use: int, now: float) -> None:
        maximum = Path(record.path).with_suffix(".max")
        try:
            peak = int(maximum.read_text())
        except (OSError, ValueError):
            peak = 0
        runner_peak = 0
        if record.sidecar:
            try:
                runner_peak = int(Path(record.sidecar).with_suffix(".max").read_text())
            except (OSError, ValueError):
                pass
        maximum_use = max(peak, use, runner_peak)
        if maximum_use > peak:
            atomic_sample(maximum, f"{maximum_use}\n")
        wave = Path(record.path).with_suffix(".wave")
        if use > 0 and use >= maximum_use / 2:
            atomic_sample(wave, f"{maximum_use} {int(now)}\n")
        elif runner_peak > 0 and runner_peak == maximum_use:
            try:
                sampled, at = map(int, Path(record.sidecar).with_suffix(".wave").read_text().split())
                if sampled == maximum_use:
                    atomic_sample(wave, f"{sampled} {at}\n")
            except (OSError, ValueError):
                pass

    def _progress_inputs(self, inputs: records.QueueInputs, processes: dict[int, gate.ProcessIdentity],
                         policy: records.AdmissionPolicy, profile_rank: int, profile_share: int) -> records.QueueInputs:
        """Capture counters and profile samples on the service loop thread."""
        attributed = iter(gate.attributed_step_uses(inputs))
        running: list[records.RunningStep] = []
        cutoff = inputs.now - step_estimator.HISTORY_DAYS * 86400
        for step in inputs.running:
            if not records.running_has_reservation(step):
                if step.step == "between steps" and step.item is None and isinstance(step.run, LiveBuildRun):
                    place = self.run_places.get(records.run_owner(step.run.pid, step.run.start_time))
                    if place is not None and place.item is not None:
                        step = replace(step, item=place.item)
                running.append(step)
                continue
            row, step, use = next(attributed)
            waiter = row.get("queue_waiter")
            if waiter is not None and "verify" in waiter:
                step = replace(step, verify=waiter["verify"])
            if row["step"] not in gate.PROGRESS_STEPS:
                running.append(step)
                continue
            memory = step.measured
            if not isinstance(memory, records.MeasuredMemory):
                running.append(step)
                continue
            sidecar = Path(row["sidecar"])
            counter = progress.read_counter(sidecar) if row["sidecar"] else progress.NoCounter()
            if isinstance(counter, progress.NoCounter) and row["sidecar"] and row["step"] != "gate":
                counter = self.progress_captures.log_counter(progress.progress_path(sidecar, "log"))
            if (isinstance(counter, progress.NoCounter) and isinstance(counter.token_wait, progress.NoTokenWait)
                    and row["step"] != "gate" and self.boot_id):
                pids = gate.process_tree({row["pid"]: row["start_time"]}, processes)
                counter = self.progress_captures.counter({pid: processes[pid].start for pid in pids}, self.boot_id)
            key = gate.reservation_profile_key(row, self.host)
            profile = self.progress_history.matching(key, cutoff, rank=profile_rank, share_percent=profile_share)
            adjusted = gate.progress_memory(row, memory, use, counter, profile, policy)
            running.append(replace(step, measured=adjusted))
            if use.owns_source and isinstance(use.use, records.AnonymousRunUse) and "reservation_id" in row:
                source = memory.anonymous_source
                if isinstance(source, records.ScopeSource):
                    reading_source: progress.ReadingSource = progress.ScopeReading(source.directory)
                    pids = tuple(sorted(source.members))
                elif isinstance(source, records.ProcessSource):
                    pids = tuple(item.pid for item in source.processes)
                    reading_source = progress.ProcessTreeReading(pids)
                else:
                    pids = ()
                    reading_source = progress.ReadingSourceNotRecorded("reading source unavailable")
                self.progress_history.observe(row["reservation_id"], key, counter, use.use.bytes, inputs.now,
                    reading_source=reading_source,
                    read_processes=lambda pids=pids, source=reading_source:
                        progress.PeakProcessesNotRecorded("reading source unavailable")
                        if isinstance(source, progress.ReadingSourceNotRecorded) else progress.read_processes(pids, self.proc.path))
        self.progress_captures.end_pass()
        return replace(inputs, running=tuple(running))

    def run_pass(self) -> gate.PassResult | gate.UnusableAdmissionConfiguration:
        return self._run_pass(self._take_configuration())

    def _read_configuration(self) -> gate.UsableAdmissionConfiguration | gate.UnusableAdmissionConfiguration:
        configuration = gate.read_admission_configuration()
        self.latest_read_configuration = configuration
        if isinstance(configuration, gate.UsableAdmissionConfiguration):
            self.last_usable_configuration = configuration.config
            try:
                with conf.diagnostics(report=False) as messages:
                    self.request_slow_seconds = conf.read("build_admission").number("request_slow_seconds")
            except conf.Unusable as error:
                records.warn_configuration_diagnostics((records.ConfigurationDiagnostic(str(error)),))
            else:
                records.warn_configuration_diagnostics(records.configuration_diagnostics(messages))
        return configuration

    def _take_configuration(self) -> gate.UsableAdmissionConfiguration | gate.UnusableAdmissionConfiguration:
        """Read the configuration only after a watch event, a watch retry, a folder change or an unusable read."""
        configuration = self.pending_configuration
        self.pending_configuration = NoPass()
        changed = self._configuration_changed()
        if not isinstance(configuration, NoPass) and not changed:
            return configuration
        last = self.latest_read_configuration
        # The watch covers only the folder the service started with; another folder has no watch events.
        moved = conf.path("build_admission") != self.config_path
        if changed or moved or self.configuration_stale or not isinstance(last, gate.UsableAdmissionConfiguration):
            self.configuration_stale = False
            return self._read_configuration()
        return last


    def _check_reading_alert(self, inputs: records.QueueInputs, result: gate.PassResult, config: records.MemoryConfig) -> None:
        """Measure unreadable holds with the service clock and start at most one sender."""
        if isinstance(inputs.host, records.ReadingUnavailable):
            path = Path(os.environ.get("BUILDLOG_MEMINFO", "/proc/meminfo"))
            reason = inputs.host.reason
        elif isinstance(inputs.pressure, records.PressureUnavailable):
            path = Path(os.environ.get("BUILDLOG_MEMORY_PRESSURE", "/proc/pressure/memory"))
            reason = inputs.pressure.reason
        else:
            self.reading_hold = NoReadingHold()
            if self.reading_alert_needs_clear:
                try:
                    self.reading_alert_needs_clear = not outage_alerts.clear(READING_ALERT_KEY, self.clock.now())
                except (OSError, ValueError) as error:
                    print(f"memory admission: cannot clear reading alert: {error}", file=sys.stderr)
            return
        self.reading_alert_needs_clear = True
        held = any(row.decision.state == "hold" and not isinstance(row.reason, records.TokenWaitingWaiter)
                   and not isinstance(row.decision.room.basis, records.WithinSlot)
                   for row in result.rows)
        if not held:
            self.reading_hold = NoReadingHold()
            return
        since = self.reading_hold.since if isinstance(self.reading_hold, UnreadableReadingHold) else self.clock.monotonic()
        self.reading_hold = UnreadableReadingHold(since, path, reason)
        elapsed = self.clock.monotonic() - since
        if elapsed < config.reading_alert_seconds:
            return
        if isinstance(self.reading_alert_delivery, ReadingAlertDelivery) and self.reading_alert_delivery.thread.is_alive():
            return
        try:
            claimed = outage_alerts.claim(READING_ALERT_KEY)
            if not isinstance(claimed, outage_alerts.AlertClaim):
                return
            thread = threading.Thread(target=deliver_reading_alert,
                                      args=(self.reading_alert_send, claimed, self.reading_hold, elapsed),
                                      name="admission-reading-alert", daemon=True)
            try:
                thread.start()
            except RuntimeError:
                outage_alerts.release(claimed)
                raise
            self.reading_alert_delivery = ReadingAlertDelivery(thread)
        except (OSError, ValueError, RuntimeError) as error:
            print(f"memory admission: cannot start reading alert: {error}", file=sys.stderr)

    def _stopped_clients(self, now: float, policy: records.AdmissionPolicy) -> dict[str, tuple[records.Waiter, float]]:
        """Name each waiting placement whose client stopped asking, with the time it last asked (List 1188)."""
        refresh = policy.timing.estimate_refresh_seconds
        limit = NO_CLIENT_REFRESH_TIMES * refresh
        # A placement not heard since this load counts from its estimate, a time its client surely asked, so a
        # reload does not restart the silent time. Each client still gets one refresh time to ask after the load.
        loaded = self.heard_from_start - (NO_CLIENT_REFRESH_TIMES - 1) * refresh
        stopped: dict[str, tuple[records.Waiter, float]] = {}
        for episode, waiting in self.waiters.items():
            if episode not in self.placement_requests:
                continue
            heard_at = self.placement_heard_at.get(episode, max(waiting.row.get("estimated_at", loaded), loaded))
            if now - heard_at >= limit:
                stopped[records.waiter_owner(waiting.row)] = (waiting.row, heard_at)
        return stopped

    def _check_no_client(self, inputs: records.QueueInputs, policy: records.AdmissionPolicy) -> None:
        """Tell the owner session once when a waiting run's queue client stops (List 1188)."""
        stopped = {f"queue-no-client:{owner}:{heard_at:.0f}": (row, heard_at)
                   for owner, (row, heard_at) in self._stopped_clients(inputs.now, policy).items()
                   if owner in inputs.stopped_clients}
        self.no_client_notices &= stopped.keys()
        for key, (row, heard_at) in stopped.items():
            if key in self.no_client_notices:
                continue
            self.no_client_notices.add(key)
            session = row.get("session_id", "")
            if not session or not switch.allowed(NO_CLIENT_ALERT):
                continue
            since = datetime.fromtimestamp(heard_at, user_zone()).strftime("%H:%M %Z")
            message = (f"Build queue: your run {row_line_name(row)} has not asked the queue since {since}.\n"
                       "Its queue client stopped, so the run cannot start. The run keeps its place, "
                       "and the runs behind it start.\nCheck the run. If it hangs, end it.")

            def notify(session: str = session, message: str = message, key: str = key) -> None:
                # The staff read stays out of the admission pass.
                _ = self.no_client_alert_send.send(run_owner_address(session), message, once_key=key)

            try:
                thread = threading.Thread(target=notify, name="admission-no-client-alert", daemon=True)
                thread.start()
            except RuntimeError as error:
                print(f"memory admission: cannot send the no-client notice: {error}", file=sys.stderr)

    def _pass_allowed_at(self) -> float:
        """Passes start at least min_pass_gap_seconds apart, so a burst of requests shares one pass."""
        config = self.last_usable_configuration
        gap = config.min_pass_gap_seconds if isinstance(config, records.MemoryConfig) else 0
        return self.last_pass_started + gap

    def _pass_gap_open(self) -> bool:
        return self.clock.monotonic() >= self._pass_allowed_at()

    def _schedule_pass(self) -> None:
        """Invalidate placement replies and make a pass due."""
        self.input_event_count += 1
        self.next_pass = min(self.next_pass, self.clock.monotonic())
        self.timer_pass = False

    def _pass_due_at(self) -> float:
        """Return when the next pass is due.

        While the reader reads at the pass interval, its reading is the pass clock, so one clock runs the passes.
        A timer pass then waits one more interval for a reading that does not come.
        """
        if self.timer_pass and not isinstance(self.system_reader, NoSystemReader):
            return self.next_pass + self.timer_interval
        return self.next_pass

    def _pass_when_open(self, configuration: gate.UsableAdmissionConfiguration | gate.UnusableAdmissionConfiguration
                        ) -> bool:
        """Run a pass now when the gap allows it. Otherwise keep the configuration and mark a pass due."""
        if self._pass_gap_open():
            _ = self._run_pass(configuration)
            return True
        if isinstance(self.pending_configuration, NoPass):
            self.pending_configuration = configuration
        self._schedule_pass()
        return False

    def _run_pass(self, configuration: gate.UsableAdmissionConfiguration | gate.UnusableAdmissionConfiguration
                  ) -> gate.PassResult | gate.UnusableAdmissionConfiguration:
        token = _PASS_PROVIDER_CONFIGURATION.set(ProviderConfiguration())
        try:
            with target_config.command_configuration():
                result = self._pass(configuration)
                if not self.stopped:
                    self._answer_parked_placements()
                return result
        finally:
            _PASS_PROVIDER_CONFIGURATION.reset(token)

    def _answer_parked_placements(self) -> None:
        parked, self.parked_placements = self.parked_placements, []
        for item in parked:
            if not item.connection.finished and item.connection.socket.fileno() >= 0:
                self._send(item.connection, self._placement_reply(item.request,
                    self.local_hold_holders.get(item.request.episode, placement.ResourceHolderUnknown())))

    def _pass(self, configuration: gate.UsableAdmissionConfiguration | gate.UnusableAdmissionConfiguration
              ) -> gate.PassResult | gate.UnusableAdmissionConfiguration:
        self.last_pass_started = self.clock.monotonic()
        self._apply_moves()
        self._prune_runs()
        self._prune_verify_run_slots()
        self.configuration = configuration
        self.pass_stale = False
        self.placement_run_limited.clear()
        self.placement_candidate_waits.clear()
        if isinstance(self.configuration, gate.UnusableAdmissionConfiguration):
            if self._reload_for_unusable_configuration(self.configuration):
                return self.configuration
            self.local_hold_holders.clear()
            self.provider_hold_holders.clear()
            self.reading_hold = NoReadingHold()
            self.next_pass = self.next_config_watch_retry
            self.timer_pass = False
            last_config = self.last_usable_configuration
            self.next_source_check = (min(self.next_source_check, self.clock.monotonic() + last_config.source_check_seconds)
                                      if isinstance(last_config, records.MemoryConfig) else float("inf"))
            self.last_inputs = self.last_result = self.last_policy = NoPass()
            self.published = NoPass()
            self.last_diagnostics = ()
            for episode, record in list(self.reservations.items()):
                if self._end_if_finished(episode, record):
                    self._prune_places()
            # No pass names a wait now, so each run asks again after the short time.
            self.episode_waits = dict.fromkeys(self.placement_requests, _ASK_AGAIN)
            self.persist()
            self._retry_guest_cleanup_actions()
            self.view_file.waiting = self.queue_file.waiting = None
            (self.state_dir / "queue.json").unlink(missing_ok=True)
            (self.state_dir / queue_snapshot.VIEW_NAME).unlink(missing_ok=True)
            for episode, waiting in tuple(self.waiters.items()):
                if self.waiters.get(episode) is not waiting:
                    continue
                refusal = wire.Refused(self.configuration.reason)
                if isinstance(waiting.connection, Connection):
                    if self._detach_admission(waiting.connection, refusal):
                        self._prune_watches()
                else:
                    self._deliver(waiting, refusal)
            return self.configuration
        config = self.configuration.config
        self.last_usable_configuration = config
        mac_returns = self._check_mac_off_probes() if self.watch_mac_return else {}
        self.next_source_check = min(self.next_source_check,
                                     self.clock.monotonic() + config.source_check_seconds)
        policy = config.policy
        self.last_diagnostics = config.diagnostics
        self._refuse_missing_lanes(self.configuration)
        for episode, record in tuple(self.reservations.items()):
            if isinstance(record.place, wire.CloudPlace):
                _ = self._end_if_finished(episode, record)
        evidence_keys: PlacementEvidenceKeys = {}
        self._settle_attempt_reports(evidence_keys)
        # Count after releases. The placement walk adds each new cloud grant.
        slots_used = self._cloud_slots_used()
        remote_start_hold_seconds = self.configuration.remote_start_hold_seconds
        mac_busy_refusals = self._prepare_placements(evidence_keys, remote_start_hold_seconds, slots_used)
        self._refresh_direct_landing_tests()
        self._mark_gpu_claims()
        self._release_natedev_of_remote_waits()
        self.local_holds = self._local_hold_reasons()
        held_owners = self._held_owners()
        captured = self._inputs(config, self.configuration.progress_profile_rank, self.configuration.peak_history_share_percent,
                                self.configuration.progress_profile_sweep_seconds)
        inputs = replace(captured.local, verify_run_owners=self._verify_run_owners())
        if self.host == "natedev" and (floor := config.free_floor_gib) is not None:
            inputs = replace(inputs, build_space=self.readings.build_space(floor))
        inputs = without_owners(inputs, held_owners)
        verify_slots = self._verify_slot_requests(inputs, policy.repository_runs)
        inputs = replace(inputs, verify_slot_requests={owner: slot.run_key for owner, slot in verify_slots.items()})
        cloud_waiters, cloud_grants = self._cloud_grant_candidates(captured.full_order, self.configuration.cloud_gate_lane)
        inputs, deferred, slots_used = self._placement_pass(inputs, captured.full_order, self.configuration,
                                                            evidence_keys, mac_busy_refusals, cloud_grants, slots_used)
        cloud_started = any(waiting.request.episode in self.reservations for waiting in cloud_waiters)
        self.last_cloud_waiters = tuple(waiting for waiting in cloud_waiters
                                        if self.waiters.get(waiting.request.episode) is waiting)
        self._publish_cloud_waits(inputs.now, self.configuration, self.last_cloud_waiters, slots_used)
        # The placement pass rebuilds the local order from the queue order. Remove held waiters again.
        inputs, returned = with_guest_claim_returns(without_owners(inputs, held_owners),
                                                    captured.queue_order, deferred, policy)
        result = gate.admission_pass(inputs, inputs.now, policy)
        if returned:
            result = replace(result, policy=replace(result.policy, returned_claims=result.policy.returned_claims | returned))
        for reservation in result.policy.returned_claims:
            del self.slots[reservation]
        self._check_reading_alert(inputs, result, config)
        self._check_no_client(inputs, policy)
        self.last_inputs, self.last_result, self.last_policy = inputs, result, policy
        by_owner = {records.waiter_owner(waiting.row): episode for episode, waiting in self.waiters.items()}
        starts = [row for row in result.rows if isinstance(row.admission, gate.ProposedAdmission)]
        # Each decision records room before its start. The loan comes from runs active before the pass.
        loan = None
        if self.host == "natedev" and starts and isinstance(room := result.policy.room, records.MemoryRoom):
            try:
                loan = records.growth_loan_bytes((part.memory for part in room.runs), policy.build_reserve_share_percent)
            except Exception as error:
                print(f"memory admission: cannot calculate the growth loan: {error}", file=sys.stderr)
        for decision in starts:
            episode = by_owner[decision.owner]
            waiting = self.waiters.get(episode)
            if waiting is None:
                continue
            cargo_folder = inputs.cargo_folders.get(decision.owner, placement.NoCargoFolder())
            placement_request = self.placement_requests.get(episode)
            if placement_request is not None:
                candidate = next(candidate for candidate in self.placement_eligibility[episode]
                    if candidate.destination.provider == "local" and isinstance(candidate.eligibility, placement.AllowedHost))
                assignment = self._new_assignment(placement_request, candidate.destination, remote_start_hold_seconds)
                key = execution_identity.attempt_key(episode, assignment.attempt)
                self.assignments[key] = replace(self.assignments[key], permission=placement.PermissionConsumed(inputs.now))
            if isinstance(cargo_folder, placement.CargoFolder):
                for slot_key, slot in list(self.slots.items()):
                    if isinstance(slot, records.ContinuationSlot) and inputs.cargo_folders.get(slot.owner) == cargo_folder:
                        del self.slots[slot_key]
            proposed = cast(gate.ProposedAdmission, decision.admission)
            self.spacing = proposed.spacing
            self._admit([waiting], config, self.configuration.peak_history_share_percent,
                        cargo_folder=cargo_folder, verify_slots=verify_slots, slots_used=slots_used,
                        room=decision.decision.room.room if loan is not None else None, loan=loan)
        self.last_result = self._waits_after_starts(result, inputs) if starts else result
        self.persist()
        for name, reading in mac_returns.items():
            self.mac_off_watches[name].delivery = self.alerts.submit(partial(self._send_mac_return_alert, name, reading))
        self._retry_guest_cleanup_actions()
        full_order = self._full_queue_order(captured.ranked_waiters)
        visible_order = self._visible_queue_order(full_order)
        published = self._project_replies(full_order, slots_used=slots_used)
        assert isinstance(published, PublishedReplies)
        self._send_local_waits(published, inputs, self.last_result, config)
        self._publish_replies(published, placement_keys=evidence_keys)
        interval = (config.waiting_pass_seconds if self.waiters or any(self._placement_waiting(request)
                    for request in self.placement_requests.values()) else config.running_pass_seconds)
        self.next_pass = self.clock.monotonic() + interval
        reader_interval = config.waiting_pass_seconds if self.reader_waiting else config.running_pass_seconds
        self.timer_pass, self.timer_interval = reader_interval <= interval, interval
        if starts or cloud_started:
            self.next_pass = self.clock.monotonic()
            self.timer_pass = False
        remaining = {owner for owner, episode in by_owner.items() if episode in self.waiters}
        snapshot_owners = (inputs.ordered_owners() | held_owners) & remaining
        ordered = [(path, row) for path, row in visible_order if (owner := records.waiter_owner(row)) in snapshot_owners
                   and published.wait_positions.get(owner, 1)]
        saved_inputs = replace(inputs, ordered=ordered, spacing=self.spacing,
                               slots=gate.return_slot_claims(inputs.slots, result.policy.returned_claims))
        self.queue_file.waiting = partial(queue_snapshot.write_queue_snapshot, self.state_dir, saved_inputs, policy)
        self._write_when_due(self.queue_file)
        if self.reader_requested:
            self.start_reader()
        if not isinstance(self.system_reader, NoSystemReader):
            self.system_reader.update(self._reading_plan(config))
        return result

    def _waits_after_starts(self, result: gate.PassResult, inputs: records.QueueInputs) -> gate.PassResult:
        """Use the current state to explain waits after the grants."""
        waiting_owners = {records.waiter_owner(waiting.row) for waiting in self.waiters.values()}
        occupied_folders = self._occupied_local_cargo_folders()
        rows: list[gate.PassRow] = []
        for row in result.rows:
            reason = row.reason
            cause = reason.cause if isinstance(reason, records.HeadAdmissionStatus) else reason
            order = row.decision.order_hold
            if (isinstance(cause, records.BehindHead) and isinstance(order, records.HeldBehindHead)
                    and records.waiter_owner(order.waiter) not in waiting_owners):
                decision = replace(row.decision, order_hold=records.NoOrderHold())
                folder = inputs.cargo_folders.get(row.owner)
                cause = (placement.CargoFolderWait(inputs.cargo_folder_holders.get(str(folder.path), ()))
                         if folder is not None and folder in occupied_folders else records.ReadyForAdmission())
                reason = (replace(reason, cause=cause, decision=decision)
                          if isinstance(reason, records.HeadAdmissionStatus) else cause)
                row = replace(row, decision=decision, reason=reason, holder=records.NoHolder())
            rows.append(row)
        return replace(result, rows=tuple(rows))

    def _send_local_waits(self, published: PublishedReplies, inputs: records.QueueInputs,
                          result: gate.PassResult, config: records.MemoryConfig) -> None:
        reading = numbered_waiting_view(published.view.reading)
        waiting_steps = reading.view.waiting
        blocker_places = reading.blocker_places()
        positions = published.wait_positions
        waiters = {records.waiter_owner(waiting.row): waiting for waiting in self.waiters.values()}
        decisions = {entry.owner: entry for entry in result.rows}
        providers = _provider_configuration()
        head = result.policy.queued_head
        head_label, head_need = "", 0
        if isinstance(head, gate.QueuedHead):
            head_owner = records.waiter_owner(head.waiter)
            if (head_waiter := waiters.get(head_owner)) is not None:
                head_label = wait_line_name(head_waiter)
                head_reason = decisions[head_owner].reason
                if isinstance(head_reason, records.HeadAdmissionStatus) and isinstance(head_reason.cause, records.NeedsMemory):
                    head_need = head.waiter["need"]
        for owner, position in positions.items():
            waiting = waiters.get(owner)
            if waiting is None or self.waiters.get(waiting.request.episode) is not waiting:
                continue
            if (entry := decisions.get(owner)) is not None:
                reason, decision, holder = entry.reason, entry.decision, entry.holder
                label = head_label
            elif (held_reason := self.local_holds.get(waiting.request.episode)) is not None:
                reason, holder = held_reason, records.NoHolder()
                decision = records.AdmissionDecision("hold", waiting.row["need"], 0, 0, 0, free_passes=False)
                label = ""
            else:
                continue
            cause = reason.cause if isinstance(reason, records.HeadAdmissionStatus) else reason
            floor_wait = gate.gpu_floor_wait(waiting.row, reason)
            order = decision.order_hold
            blocker_phrase = ""
            text = reason_phrase(reason, waiting_steps)
            if isinstance(cause, records.BehindHead) and isinstance(order, records.HeldBehindHead):
                blocker_owner = records.waiter_owner(order.waiter)
                if blocker_owner in waiters and (blocker := decisions.get(blocker_owner)) is not None:
                    blocker_position = positions.get(blocker_owner, records.BLOCKER_EVIDENCE_UNAVAILABLE)
                    if isinstance(blocker_position, int) and blocker_position > 0:
                        text = f"behind #{blocker_position}"
                    elif blocker_position == 0:
                        blocker_position = records.BLOCKER_EVIDENCE_UNAVAILABLE
                    blocker_phrase = records.blocking_wait_phrase(blocker.reason, waiting_steps,
                        follower_place=blocker_position, blocker_places=blocker_places)
                    if text == "behind #1" and blocker_phrase == records.LOCAL_MEMORY_WAIT:
                        blocker_phrase = ""
            reply = wire.Wait(reason, position, "" if floor_wait else label, text,
                self._wait_snapshot(waiting, decision, inputs, config, reason, holder,
                                    "" if floor_wait else head_label, 0 if floor_wait else head_need, blocker_phrase,
                                    self._aws_gate_refusal(waiting.request.episode, waiting.request.identity.gate_targets,
                                                           providers, published.cloud_slots_used)))
            if waiting.last_reply != reply or inputs.now - waiting.last_sent >= config.wait_reply_seconds:
                self._deliver(waiting, reply)
                waiting.last_reply, waiting.last_sent = reply, inputs.now

    def _register_cloud_group(self, place: wire.CloudPlace, group: status_wire.CloudGroup, identity: wire.Identity
                              ) -> wire.Refused | None:
        previous = self.pending_cloud_groups.get(group.key)
        if previous is not None:
            if previous.target != place.target or previous.group != group:
                return wire.Refused("cloud group members disagree on the group")
            if previous.unit:
                return None
        elif any(isinstance(record.place, wire.CloudPlace) and isinstance(record.place.group, status_wire.CloudGroup)
                 and record.place.group.key == group.key for record in self.reservations.values()):
            return wire.Refused("cloud group already has reservations")

        session = previous.session_id if previous is not None and previous.session_id else identity.session_id
        unit = identity.unit if session == identity.session_id else ""
        if not unit and session:
            unit = gate.queue_unit(unit, session, gate.session_units([session]))
        pending = PendingCloudGroup(place.target, group, unit, session)
        if pending == previous:
            return None
        self.pending_cloud_groups[group.key] = pending
        if previous is None and self.proc.owner_start(group.coordinator.pid) == LiveOwnerIdentity(group.coordinator.start_time):
            self._watch_owner(group.coordinator)
        self.persist()
        return None

    def _cloud_groups(self, waiting_cloud: Iterable[WaitingAdmission],
                      lane: target_config.LaneLimit | target_config.MissingLane
                      ) -> dict[str, list[WaitingAdmission]]:
        groups: dict[str, list[WaitingAdmission]] = {}
        for waiting in tuple(waiting_cloud):
            request = waiting.request
            assert isinstance(request, wire.AdmitRequest) and isinstance(request.place, wire.CloudPlace)
            if isinstance(group := request.place.group, status_wire.CloudGroup):
                if not owner_may_be_live(self.proc.owner_start(request.owner.pid), request.owner.start_time):
                    self._remove_waiter(waiting)
                    continue
                groups.setdefault(group.key, []).append(waiting)
        refused: list[tuple[WaitingAdmission, wire.Refused]] = []
        removed = False
        for key, pending in tuple(self.pending_cloud_groups.items()):
            group = pending.group
            coordinator = group.coordinator
            members = groups.get(key, [])
            reason = ""
            if not owner_may_be_live(self.proc.owner_start(coordinator.pid), coordinator.start_time):
                reason = "cloud group coordinator no longer exists"
            elif isinstance(lane, target_config.CappedLane) and group.size > lane.count:
                reason = f"cloud group needs {group.size} slots but only {lane.count} are configured"
            elif len(members) > group.size:
                reason = "cloud group has more members than slots"
            if reason:
                reply = wire.Refused(reason)
                del self.pending_cloud_groups[key]
                _ = groups.pop(key, None)
                removed = True
                for member in members:
                    self.ledger[member.request.episode] = ReplayEntry(reply, self.clock.now())
                    refused.append((member, reply))
        if removed:
            self.persist()
            for waiting, reply in refused:
                self._remove_waiter(waiting, reply)
            self._prune_watches()
        return groups

    def _cloud_slots_used(self) -> int:
        legacy = sum(isinstance(record.place, wire.CloudPlace) for record in self.reservations.values())
        placed = sum(_holds_scaler_slot(saved) for saved in self.assignments.values())
        return legacy + placed

    def _cloud_slots_full(self, slots_used: int | None) -> bool:
        configuration = self.configuration
        if not isinstance(configuration, gate.UsableAdmissionConfiguration):
            return True
        used = self._cloud_slots_used() if slots_used is None else slots_used
        return used >= configuration.cloud_gate_lane_count

    def _cloud_gate_limit_refusal(self, slots_used: int
                                 ) -> records.AwsGateLimitReached | records.NoAwsGateRefusal:
        configuration = self.configuration
        if isinstance(configuration, gate.UsableAdmissionConfiguration):
            limit = configuration.cloud_gate_lane_count
            if slots_used >= limit:
                return records.AwsGateLimitReached(slots_used, limit)
        return records.NoAwsGateRefusal()

    def _aws_gate_refusal(self, episode: str, targets: placement.GateTargets | None,
                          providers: ProviderConfiguration, slots_used: int) -> records.AwsGateRefusal:
        """Read the AWS refusal for a step in local admission."""
        candidates = tuple(item for item in self.placement_eligibility.get(episode, ())
                           if item.destination.provider == "scaler")
        off = ("off", placement.CLOUD_GATE_OFF_REASON)
        eligible = {item.destination.target for item in candidates
                    if not isinstance(item.eligibility, placement.FixedExclusion) or item.eligibility.reason in off}
        # A saved refusal explains the original route. Report the current lane state.
        omitted = (not candidates and targets is not None
                   and dict(targets.exclusions).get(placement.SCALER_GATE_REASON_LABEL) in off)
        if not eligible and not omitted:
            return records.NoAwsGateRefusal()
        lanes = {name: open_lane for name, open_lane in providers.scaler_lanes_open.items() if omitted or name in eligible}
        if lanes and not any(lanes.values()):
            return records.AwsGateOff()
        if any(lanes.get(item.destination.target, False) and item.eligibility == CLOUD_SLOTS_FULL
               for item in candidates):
            return self._cloud_gate_limit_refusal(slots_used)
        return records.NoAwsGateRefusal()

    def _cloud_grant_candidates(self, ordered: list[tuple[Path, records.RankedWaiter]],
                                lane: target_config.LaneLimit | target_config.MissingLane
                                ) -> tuple[list[WaitingAdmission], dict[str, list[WaitingAdmission]]]:
        """An incomplete group holds the direct cloud requests behind it."""
        groups = self._cloud_groups((waiting for waiting in self.waiters.values()
            if isinstance(waiting.request, wire.AdmitRequest) and isinstance(waiting.request.place, wire.CloudPlace)), lane)
        waits: list[WaitingAdmission] = []
        grants: dict[str, list[WaitingAdmission]] = {}
        blocked = False
        for _, row in ordered:
            row_id = row.get("move_id", "")
            if row_id.startswith(CLOUD_GROUP_ROW):
                key = row_id.removeprefix(CLOUD_GROUP_ROW)
                pending = self.pending_cloud_groups.get(key)
                if pending is None:
                    continue
                members = groups.get(key, [])
                blocked = blocked or len(members) != pending.group.size
            elif row_id.startswith(CLOUD_REQUEST_ROW):
                members = [self.waiters[row_id.removeprefix(CLOUD_REQUEST_ROW)]]
            else:
                continue
            waits.extend(members)
            if not blocked:
                grants[row_id] = members
        return waits, grants

    def _publish_cloud_waits(self, now: float, configuration: gate.UsableAdmissionConfiguration,
                             waiting_cloud: Iterable[WaitingAdmission], slots_used: int) -> None:
        config = configuration.config
        reason = wire.CloudSlotWait(slots_used, configuration.cloud_gate_lane_count)
        for position, waiting in enumerate(waiting_cloud, 1):
            snapshot = AdmissionWaitSnapshot(records.AdmissionDecision("hold", 0, 0, 0, 0),
                replace(waiting.request.profile.peak, bytes=0), (), 0,
                waiting.request.profile.repo, waiting.request.profile.step, config.policy, config.diagnostics)
            reply = wire.Wait(reason, position, "", reason.text, snapshot)
            if waiting.last_reply != reply or now - waiting.last_sent >= config.wait_reply_seconds:
                self._deliver(waiting, reply)
                waiting.last_reply, waiting.last_sent = reply, now

    def _cloud_reading(self, reading: records.QueueRead, configuration: gate.UsableAdmissionConfiguration,
                       waiting_cloud: Iterable[WaitingAdmission], used: int
                       ) -> records.QueueRead | wire.CloudQueueRead:
        rows: list[wire.CloudRow] = []
        reservations = [record for record in self.reservations.values() if isinstance(record.place, wire.CloudPlace)]
        slots = configuration.cloud_gate_lane_count
        recorded_launch = False
        for record in reservations:
            place = record.place
            assert isinstance(place, wire.CloudPlace)
            waiter = record.queue_waiter
            identity = wire.Identity(waiter.get("session_id", ""), waiter.get("session_name", ""),
                record.step, record.worktree, waiter.get("unit", ""), job=record.gate_job,
                verify=waiter.get("verify", records.NotVerifyCall()), gate_targets=waiter.get("gate_targets"),
                item=waiter.get("item"))
            sidecar = Path(record.sidecar)
            started_at = step_estimator.epoch(record.admitted_at)
            current = cloud_progress.read(sidecar) if record.sidecar else cloud_progress.NoCloudProgress()
            if isinstance(current, cloud_progress.NoCloudProgress) or current.updated_at < started_at:
                current = cloud_progress.NoCloudProgress()
            elif not record.cloud_launch_seen:
                record = replace(record, cloud_launch_seen=True)
                self.reservations[record.episode] = record
                recorded_launch = True
            if record.cloud_launch_seen:
                counter = progress.read_counter(sidecar) if record.sidecar else progress.NoCounter()
                wait_state = records.ReadyForAdmission()
            else:
                counter = progress.NoCounter()
                wait_state = wire.CloudSlotWait(used, slots, status_wire.ReservedCloudSlot())
            rows.append(wire.CloudRow(record.owner, identity, place, waiter["since"], started_at,
                current, counter, wait_state))
        if recorded_launch:
            self.persist()
        for waiting in waiting_cloud:
            request = waiting.request
            assert isinstance(request, wire.AdmitRequest) and isinstance(request.place, wire.CloudPlace)
            sidecar = Path(request.sidecar)
            rows.append(wire.CloudRow(request.owner, request.identity, request.place, waiting.row["since"], 0.0,
                cloud_progress.read(sidecar) if request.sidecar else cloud_progress.NoCloudProgress(),
                progress.read_counter(sidecar) if request.sidecar else progress.NoCounter(), wire.CloudSlotWait(used, slots)))
        if not rows and not used:
            return reading
        return wire.CloudQueueRead(reading.view, reading.explanation, reading.ordered, reading.diagnostics,
            tuple(rows), slots, cloud_gate_stale_pushes=configuration.cloud_gate_stale_pushes, cloud_slots_used=used)

    def _with_cloud_wait_order(self, reading: records.QueueRead,
                               full_order: list[tuple[Path, records.RankedWaiter]]) -> records.QueueRead:
        """Publish the order of visible waits, including the members of each cloud group."""
        if not isinstance(reading, wire.CloudQueueRead):
            return reading
        owners = {cloud.owner for cloud in reading.cloud if isinstance(cloud.wait, wire.CloudSlotWait)
                  and isinstance(cloud.wait.state, status_wire.WaitingForCloudSlot)}
        if not owners:
            return reading
        cloud_waits: dict[str, list[records.Waiter]] = {}
        for waiting in self.last_cloud_waiters:
            request = waiting.request
            assert isinstance(request, wire.AdmitRequest) and isinstance(request.place, wire.CloudPlace)
            if request.owner in owners and self.waiters.get(request.episode) is waiting:
                cloud_waits.setdefault(_cloud_wait_id(request.episode, request.place), []).append(waiting.row)
        local = {row.get("move_id", ""): row for _, row in reading.ordered}
        ordered: list[records.RankedWaiter] = []
        for _, row in full_order:
            row_id = row.get("move_id", "")
            if row_id in local:
                ordered.append(local[row_id])
            else:
                ordered.extend(gate.rank_waiter(member) for member in cloud_waits.get(row_id, ()))
        return replace(reading, explanation=replace(reading.explanation, ordered=tuple(ordered)))

    def _placement_wait_reading(self, reading: records.QueueRead,
                                routed: dict[str, wire.PlacementRequest]) -> records.QueueRead:
        candidates = dict(reading.explanation.decided_from.placement_candidates)
        if not candidates:
            return reading
        published: dict[tuple[int, float], tuple[placement.CandidateEligibility, ...]] = {}
        for step, (_, row) in zip(reading.view.waiting, reading.ordered, strict=True):
            named = candidates.get(records.waiter_owner(row), ())
            if not named:
                continue
            request = routed.get(row.get("move_id", ""))
            published[(step.pid, step.since)] = (
                self._with_placement_candidate_waits(request.episode, named, for_queue_row=True)
                if request is not None else named)

        def with_candidates(step: records.WaitingStep) -> records.WaitingStep:
            named = published.get((step.pid, step.since), ())
            if not named:
                return step
            reason = step.reason
            if isinstance(reason, placement.AllTargetsExcluded) and any(
                    candidate.eligibility == placement.FixedExclusion(placement.MAC_PERMISSION_WITHOUT_PLACE) for candidate in named):
                # The page shows this reason before the candidates, so it also says that the permission has no effect (List 6427).
                reason = placement.all_targets_excluded(named) or reason
            return replace(step, placement_candidates=named, reason=reason)

        waiting = tuple(with_candidates(step) for step in reading.view.waiting)
        head, line = reading.explanation.head, reading.explanation.line
        if isinstance(head, records.HeadExplanation):
            head = replace(head, waiter=with_candidates(head.waiter))
        line = replace(line, steps=tuple(replace(entry, waiter=with_candidates(entry.waiter)) for entry in line.steps))
        return replace(reading, view=replace(reading.view, waiting=waiting),
                       explanation=replace(reading.explanation, head=head, line=line))

    def _local_placement_reading(self, reading: records.QueueRead) -> records.QueueRead:
        candidates: dict[str, tuple[placement.CandidateEligibility, ...]] = {}
        for episode, record in self.reservations.items():
            request = self.placement_requests.get(episode)
            assignment = self.assignments.get(self.current_assignments.get(episode, ""))
            if (request is not None and assignment is not None
                    and assignment.assignment.destination.provider == "local"):
                candidates[record.reservation_id] = assignment.placement_candidates or self._placement_candidate_reading(request)
        nested_targets = {report.reservation: report.gate_targets for connection in self.connections.values()
                          if (report := connection.parent_gate) is not None}
        if not candidates and not nested_targets:
            return reading

        def with_targets(step: records.RunningStep, reservation: str) -> records.RunningStep:
            if (targets := nested_targets.get(reservation)) is not None:
                return replace(step, gate_targets=targets, placement_candidates=())
            if named := candidates.get(reservation):
                return replace(step, placement_candidates=named)
            return step

        reservations = iter(reading.explanation.decided_from.reservations)
        running: list[records.RunningStep] = []
        explained: list[records.ExplainedRunningStep] = []
        for step, entry in zip(reading.view.running, reading.explanation.running, strict=True):
            reservation = next(reservations).get("reservation_id", "") if records.running_has_reservation(step) else ""
            running.append(with_targets(step, reservation))
            explained.append(replace(entry, step=with_targets(entry.step, reservation)))
        return replace(reading, view=replace(reading.view, running=tuple(running)),
                       explanation=replace(reading.explanation, running=tuple(explained)))

    def _placement_reading(self, reading: records.QueueRead) -> records.QueueRead:
        reading = self._local_placement_reading(reading)
        remote: list[records.RunningStep] = []
        local_indices = (index for index, entry in enumerate(reading.explanation.running)
                         if records.running_has_reservation(entry.step))
        local_owners = {(row["pid"], row["start_time"]): index for row, index in
                        zip(reading.explanation.decided_from.reservations, local_indices, strict=True)}
        preparations: dict[int, records.RunningStep] = {}
        preparation_names = None
        # The build runs whose current step runs on another machine (List 718).
        remote_runs: set[tuple[int, str]] = set()
        now = self.clock.now()
        for key, saved in self.assignments.items():
            assignment = saved.assignment
            report = saved.terminal_report
            watch = self.guest_cleanup_watches.get(key)
            overdue = watch is not None and watch.overdue
            if (assignment.destination.provider == "local"
                    or not overdue and isinstance(report, placement.TerminalAttemptReport)
                    and isinstance(report.outcome, placement.AttemptLost)):
                continue
            request = self.placement_requests.get(assignment.episode)
            indexed = self.current_assignments.get(assignment.episode) == key
            if (overdue and isinstance(saved.permission, placement.PermissionConsumed)
                    and (not indexed or request is None
                         or (request.owner, request.since) != (assignment.owner, assignment.since))):
                remote.append(records.RunningStep("", "", "gate", "", 0,
                    records.RemoteMemoryUnavailable("remote memory is unavailable"), pid=records.PidNotRecorded(),
                    started_at=saved.permission.consumed_at, assignment_host=assignment.destination.host,
                    assignment_target=assignment.destination.target,
                    placement_candidates=(placement.CandidateEligibility(assignment.destination,
                        placement.TemporaryExclusion(GUEST_CLEANUP_UNCONFIRMED)),),
                    execution=execution_identity.ExecutionEvidenceUnavailable(GUEST_CLEANUP_UNCONFIRMED, now),
                    mac_placement=f"{assignment.episode}/{assignment.attempt}",
                    what=_guest_slot_name(assignment, request), item=saved.item))
                continue
            if request is None:
                continue
            evidence = (execution_identity.ObservedExecution(saved.guest_start)
                if isinstance(saved.guest_start, execution_identity.GuestExecution)
                else self.execution_evidence.get(key, execution_identity.ExecutionEvidenceUnavailable(
                    "execution evidence is unavailable", self.clock.now())))
            policy_key = self.placement_host_keys.get((request.episode, assignment.destination))
            host_evidence = self.host_evidence(policy_key) if policy_key is not None else None
            retained = False
            if isinstance(host_evidence, placement.FreshHostEvidence):
                retained = any(claim.reference.episode == assignment.episode and claim.reference.attempt == assignment.attempt
                    for claim in (*host_evidence.claims, *host_evidence.cleanup_claims))
                if not isinstance(evidence, execution_identity.ObservedExecution):
                    evidence = next((execution for reference, execution in host_evidence.executions
                        if reference == saved.provider), evidence)
            current = isinstance(saved.state, placement.CurrentAssignment)
            if not current and not retained:
                continue
            guest = is_mac_linux_guest(assignment.destination)
            holder = saved.holder
            identity = self._placement_identity(request)
            job = self._placement_job(request)
            project = gate.step_project(request.profile.repo)
            # The process that holds the remote claim also reserves memory for local preparation.
            if (assignment.destination.provider == "ssh" and not guest
                    and isinstance(holder, placement.ClaimHolderIdentity) and holder.host == self.host
                    and (index := local_owners.get((holder.pid, holder.start_time))) is not None):
                if current:
                    local_step = reading.view.running[index]
                    title = local_step.what
                    if project and isinstance(job, StepJob):
                        if preparation_names is None:
                            try:
                                preparation_names = read_step_names()
                            except conf.Unusable:
                                preparation_names = StepNames({})
                        title = f"{project} · {preparation_names.shown(job.step)}"
                    # Kill uses the local job from the reservation.
                    preparations[index] = replace(local_step, project=project, route=request.route,
                                                  assignment_target=assignment.destination.target, what=title,
                                                  item=saved.item or identity.item or local_step.item)
                continue
            permission = saved.permission
            consumed = current and indexed and isinstance(permission, placement.PermissionConsumed)
            consumed_at = permission.consumed_at if isinstance(permission, placement.PermissionConsumed) else 0
            local = request.local
            scaler = assignment.destination.provider == "scaler"
            hana_gpu = is_box_destination(assignment.destination)
            sidecar = (Path(local.sidecar) if (guest or scaler or hana_gpu) and consumed
                       and isinstance(local, wire.LocalAdmissionContext) and local.sidecar else None)
            reported_vcpus: int | records.GuestCpuCountUnavailable = records.GuestCpuCountUnavailable()
            if sidecar is None:
                counter, use = progress.NoCounter(), remote_use.NOT_READ
            elif hana_gpu:
                counter, use = hana_gpu_samples(sidecar, consumed_at)
            else:
                counter = self.counter_samples.read(sidecar)
                if guest:
                    use, reported_vcpus = records.read_guest_use(sidecar, assignment.attempt, consumed_at=consumed_at)
                else:
                    use = self.use_samples.read(sidecar)
            if isinstance(request.run, wire.RunIdentity):
                remote_runs.add((request.run.pid, request.run.start_time))
            confirmed = None
            if consumed and guest and (isinstance(saved.confirmed_guest_start, records.ConfirmedGuestStart)
                                       or confirms_guest_run(assignment, evidence)):
                attempt = assignment.attempt
                memory = (records.read_guest_memory(sidecar, attempt, now) if sidecar is not None
                          else records.GuestMemoryUnavailable())
                vcpus = (records.read_guest_cpu_count(sidecar, attempt) if sidecar is not None
                         else records.GuestCpuCountUnavailable())
                confirmed = records.ConfirmedGuest(attempt, memory, vcpus if isinstance(vcpus, int) else reported_vcpus)
            cleanup_unconfirmed = consumed and guest and (overdue or self._guest_cleanup_unconfirmed(saved))
            if cleanup_unconfirmed:
                evidence = execution_identity.ExecutionEvidenceUnavailable(GUEST_CLEANUP_UNCONFIRMED, now)
            pid: int | records.PidNotRecorded = records.PidNotRecorded()
            if isinstance(evidence, execution_identity.ObservedExecution) and isinstance(evidence.identity, execution_identity.ProcessExecution):
                pid = evidence.identity.pid
            remote.append(records.RunningStep(identity.session_id, identity.name, identity.step or request.profile.step,
                identity.folder or request.profile.worktree, 0, records.RemoteMemoryUnavailable("remote memory is unavailable"),
                pid=pid, started_at=consumed_at,
                unit=identity.unit, project=project, execution=evidence,
                assignment_host=assignment.destination.host, verify=identity.verify,
                assignment_target=assignment.destination.target,
                assignment_key=key if hana_gpu else "",
                trace_id=worker.remote_id(assignment.attempt) if consumed and (worker := self._trace_worker()) else "",
                remote_claim=(saved.provider if assignment.destination.target == "mac" or hana_gpu
                              else placement.NoProviderClaim()),
                placement_candidates=saved.placement_candidates or self._placement_candidate_reading(request),
                confirmed_guest=confirmed, counter=counter, remote_use=use,
                route=request.route, job=job,
                gate_targets=identity.gate_targets,
                mac_placement=f"{assignment.episode}/{assignment.attempt}"
                    if assignment.destination.provider == "mac" or confirmed is not None or cleanup_unconfirmed else "",
                what=identity.what,
                owner_run=(_live_run(request.run) if isinstance(request.run, wire.RunIdentity) else NoLiveBuildRun()),
                item=saved.item or identity.item))
        self.counter_samples.end_reading()
        self.use_samples.end_reading()
        if not remote and not preparations:
            return reading

        def elsewhere(step: records.RunningStep) -> bool:
            # One run has one row: the natedev part of a run whose step runs on another machine gets no row.
            return (isinstance(step.measured, records.UnownedSliceMemory) and isinstance(step.run, LiveBuildRun)
                    and (step.run.pid, step.run.start_time) in remote_runs)

        explained = tuple(records.ExplainedRunningStep(step, records.AdmissionTimeNotRecorded(), 0, 0, 0,
            owner=records.execution_group(step, str(index))) for index, step in enumerate(remote))
        local = tuple(preparations.get(index, step) for index, step in enumerate(reading.view.running)
                      if not elsewhere(step))
        local_explained = tuple(replace(entry, step=preparations[index]) if index in preparations else entry
                                for index, entry in enumerate(reading.explanation.running) if not elsewhere(entry.step))
        return replace(reading, view=replace(reading.view, running=(*local, *remote)),
            explanation=replace(reading.explanation, running=(*local_explained, *explained)))

    def _guest_cleanup_unconfirmed(self, saved: records.SavedPlacementAssignment) -> bool:
        report = saved.terminal_report
        if (isinstance(report, placement.TerminalAttemptReport)
                and isinstance(report.path, placement.DispatchPathPending)):
            return True
        owner = saved.assignment.owner
        return (owner.host == self.host and self._confirmed_local_holder_ended(saved.holder)
                and not owner_may_be_live(self.proc.owner_start(owner.pid), owner.start_time))

    def _check_guest_cleanup(self, key: str, saved: records.SavedPlacementAssignment) -> None:
        report = saved.terminal_report
        pending_since = (report.received_at if isinstance(report, placement.TerminalAttemptReport)
                         and isinstance(report.path, placement.DispatchPathPending) else None)
        owner = saved.assignment.owner
        owner_ended_without_holder = (isinstance(saved.holder, placement.ClaimHolderUnconfirmed)
                                      and owner.host == self.host
                                      and not owner_may_be_live(self.proc.owner_start(owner.pid), owner.start_time))
        if (pending_since is None and key not in self.manual_guest_settlement
                and not owner_ended_without_holder and not self._confirmed_local_holder_ended(saved.holder)):
            _ = self.guest_cleanup_watches.pop(key, None)
            return
        now = self.clock.monotonic()
        watch = self.guest_cleanup_watches.get(key)
        if watch is None:
            since = now if pending_since is None else now - max(0, self.clock.now() - pending_since)
            watch = GuestCleanupWatch(since)
            self.guest_cleanup_watches[key] = watch
        limit = _guest_wait_limit()
        if not isinstance(limit, int) or now < watch.since + limit:
            return
        watch.overdue = True
        if now < watch.next_alert_at or not switch.allowed(PLACEMENT_ALERT):
            return
        if watch.alert is not None and (not watch.alert.done()
                or watch.alert.exception() is None and watch.alert.result()):
            return
        assignment = saved.assignment
        from scripts.build_targets.mac_linux import guest_row_id

        name = _guest_slot_name(assignment, self.placement_requests.get(assignment.episode))
        message = (f"Mac Linux cleanup unconfirmed for {name} (attempt {guest_row_id(key)}). "
                   f"The guest slot is still held after {limit} seconds.")
        watch.next_alert_at = now + limit
        watch.alert = self.alerts.submit(partial(self._send_guest_cleanup_alert, assignment, key, message))

    def _send_guest_cleanup_alert(self, assignment: placement.PlacementAssignment, key: str, message: str) -> bool:
        """Check saved end proof before sending the alert."""
        from scripts.build_targets.mac_linux import EndProofSaved, guest_cleanup_action

        provider = mac_linux_provider()
        attempt = placement.scaler_attempt_number(assignment.attempt)
        try:
            notice = provider.guest_cleanup_notice(assignment.episode, attempt)
            if isinstance(notice, EndProofSaved):
                return True
            link = guest_cleanup_action(key, message + notice.detail)
            # The journal can receive end proof while the action store creates the action.
            notice = provider.guest_cleanup_notice(assignment.episode, attempt)
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
        if isinstance(notice, EndProofSaved):
            return True
        return self.settlement_alert_send.send_build_queue_alert(
            f"{message}{notice.detail} Hand step: {link}", once_key=f"guest-cleanup-{key}")

    def _retry_guest_cleanup_actions(self) -> None:
        """Complete actions only after the pass saves each slot closure."""
        if not self.pending_guest_cleanup_actions:
            return
        from scripts.build_targets.mac_linux import complete_guest_cleanup_action

        for key, job in tuple(self.guest_cleanup_action_jobs.items()):
            if job.done():
                del self.guest_cleanup_action_jobs[key]
                if job.exception() is None and job.result():
                    self.pending_guest_cleanup_actions.discard(key)
        for key in self.pending_guest_cleanup_actions.difference(self.guest_cleanup_action_jobs):
            self.guest_cleanup_action_jobs[key] = self.alerts.submit(partial(complete_guest_cleanup_action, key))

    def _local_occupancy(self, inputs: records.QueueInputs) -> records.LocalAdmissionOccupancy:
        captured = {row.get("reservation_id"): row for row in inputs.reservations}
        reservations: list[records.Reservation] = []
        for record in self.reservations.values():
            if isinstance(record.place, wire.CloudPlace):
                continue
            row = captured.get(record.reservation_id)
            if row is None:
                row = reservation_row(record)
                # Admission used the waiter owner when it granted this reservation.
                build_run = record.queue_waiter.get("build_run")
                if build_run is not None:
                    row["build_run"] = build_run
                resolve_reservation_repository(row, record)
            reservations.append(row)
        return records.LocalAdmissionOccupancy(tuple(reservations), self._verify_run_owners())

    def _project_replies(self, full_order: list[tuple[Path, records.RankedWaiter]], *,
                         slots_used: int | None = None) -> PublishedReplies | NoPass:
        if (not isinstance(self.configuration, gate.UsableAdmissionConfiguration)
                or not isinstance(self.last_inputs, records.QueueInputs)
                or not isinstance(self.last_policy, records.AdmissionPolicy)
                or not isinstance(self.last_result, gate.PassResult)):
            return NoPass()
        if slots_used is None:
            slots_used = self._cloud_slots_used()
        providers = _provider_configuration()
        hidden = self._hidden_speculative_waits()
        ordered = self._published_queue_order(self._visible_queue_order(full_order), hidden)
        reading = replace(gate.queue_read_from_pass(self.last_inputs, self.last_policy, self.last_result),
                          diagnostics=self.last_diagnostics)
        if (isinstance(self.trace_policy, memory_trace.MemoryTracePolicy)
                and isinstance(self.system_reader, OperatingSystemReader)):
            self.system_reader.record_trace_reserves(reading.explanation)
        local = {path: replace(step, verify=row.get("verify", step.verify))
                 for (path, row), step in zip(reading.ordered, reading.view.waiting, strict=True)}
        held_reasons = {records.waiter_owner(self.waiters[episode].row): reason
                        for episode, reason in self.local_holds.items() if episode in self.waiters}
        routed = {place.move_id: request for request in self.placement_requests.values()
                  if (place := self.places.get(_place_key(request.owner, request.since))) is not None
                  and place.episode == request.episode}
        visible: list[records.WaitingStep] = []
        took_places = self._took_places()
        for path, row in ordered:
            owner = records.waiter_owner(row)
            took_place = took_places.get(owner, "")
            row_id = row.get("move_id", "")
            restored = row_id in hidden
            request = routed.get(row_id)
            if path in local and not restored:
                step = local[path]
                aws = self._aws_gate_refusal(request.episode if request is not None else "", step.gate_targets,
                                             providers, slots_used)
                if took_place or not isinstance(aws, records.NoAwsGateRefusal):
                    step = replace(step, took_place=took_place, aws_gate_refusal=aws)
                visible.append(step)
                continue
            if restored:
                visible.append(records.WaitingStep(row["pid"], row.get("session_id", ""), row.get("session_name", ""),
                    row.get("step", ""), row.get("folder", ""), row["since"], row["need"],
                    records.MachineChoiceWait(), row.get("unit", ""),
                    project=gate.step_project(row.get("repository_name", "")), run=row.get("build_run", NoLiveBuildRun()),
                    route=records.waiter_route(row), verify=row.get("verify", records.NotVerifyCall()),
                    job=row.get("job", GATE_JOB_NOT_RECORDED), what=row.get("what", ""),
                    gate_targets=row.get("gate_targets"), item=row.get("item")))
                continue
            candidates = self.placement_eligibility.get(request.episode, ()) if request is not None else ()
            targets = tuple(dict.fromkeys(item.destination.target for item in candidates
                if item.destination.provider != "local" and not isinstance(item.eligibility, placement.FixedExclusion)))
            reason = held_reasons.get(owner) or placement.all_targets_excluded(candidates) or records.ReadyForAdmission()
            if (request is not None and not isinstance(reason, records.HomeHeld)
                    and self._local_placement_eligibility(request) == placement.TemporaryExclusion("blocked")):
                holder = self.local_hold_holders.get(request.episode)
                reason = records.HomeHeld(holder.unit if isinstance(holder, placement.ResourceHolderUnit) else "", "")
            visible.append(records.WaitingStep(row["pid"], row.get("session_id", ""), row.get("session_name", ""),
                row.get("step", ""), row.get("folder", ""), row["since"], row["need"],
                reason, row.get("unit", ""), route=records.waiter_route(row),
                job=row.get("job", GATE_JOB_NOT_RECORDED), ci_runner=row.get("ci_runner", ""),
                ci_job_start=records.waiter_job_start(row), github_run=records.waiter_github_run(row),
                verify=row.get("verify", records.NotVerifyCall()), placement_targets=targets,
                placement_candidates=candidates if "gate_targets" in row else (),
                gate_targets=row.get("gate_targets"),
                speculative_copy=request is not None and isinstance(request.purpose, placement.SpeculativeCopy),
                took_place=took_place, what=row.get("what", ""), item=row.get("item"),
                aws_gate_refusal=(self._aws_gate_refusal(request.episode, row.get("gate_targets"), providers, slots_used)
                                  if request is not None and isinstance(reason, records.HomeHeld)
                                  else records.NoAwsGateRefusal())))
        reading = replace(reading, ordered=ordered, view=replace(reading.view, waiting=tuple(visible)))
        reading = self._placement_reading(self._placement_wait_reading(reading, routed))
        positions = wait_positions(reading)
        move_line = self._current_move_line(reading.ordered, self._movable_wait_ids() - hidden, positions)
        reading = replace(reading, view=replace(reading.view, move_line=move_line))
        remaining_cloud = (waiting for waiting in self.last_cloud_waiters
                           if self.waiters.get(waiting.request.episode) is waiting)
        reading = replace(self._cloud_reading(reading, self.configuration, remaining_cloud, slots_used),
                          held_places=numbered_kept(self.held_places, move_line))
        reading = self._with_cloud_wait_order(reading, full_order)
        occupancy = self._local_occupancy(self.last_inputs)
        explain = wire.ExplainReply(reading.explanation, self.last_diagnostics)
        view = wire.ViewReply(replace(reading, explanation=replace(reading.explanation, local_occupancy=occupancy)))
        waits = self.published.placement_waits if isinstance(self.published, PublishedReplies) else {}
        return PublishedReplies(view, explain, positions, waits, slots_used, providers)

    def _publish_replies(self, published: PublishedReplies | NoPass, *,
                         placement_keys: PlacementEvidenceKeys | None = None) -> None:
        if isinstance(published, NoPass):
            return
        self.published = published
        if placement_keys is not None:
            published.placement_waits = self._publish_placement_waits(placement_keys)
            if not self.stopped:
                self._write_episode_files()
        assert isinstance(self.configuration, gate.UsableAdmissionConfiguration)
        config = self.configuration.config
        written_at = self.clock.now()
        longest_interval = max(config.running_pass_seconds, config.waiting_pass_seconds, config.min_pass_gap_seconds)
        # The next state can wait one write interval before it reaches the file.
        fresh_until = written_at + longest_interval + config.waiting_pass_seconds
        self.view_file.waiting = lambda: queue_snapshot.write_view_snapshot(
            self.state_dir, written_at, fresh_until, self.reply_bytes(published.view))
        self._write_when_due(self.view_file)

    def _write_when_due(self, snapshot: SnapshotFile) -> None:
        """Write the waiting state of a published file when its write interval has passed."""
        if (now := self.clock.monotonic()) >= snapshot.due_at(self._snapshot_interval()):
            snapshot.write(now)

    def _snapshot_interval(self) -> float:
        config = self.last_usable_configuration
        return config.waiting_pass_seconds if isinstance(config, records.MemoryConfig) else 0.0

    def _publish_placement_waits(self, keys: PlacementEvidenceKeys) -> dict[str, PublishedPlacementWait]:
        """Keep the wait reply of each waiting placement, and the line of its episode file."""
        waits: dict[str, PublishedPlacementWait] = {}
        self.episode_waits = dict.fromkeys(self.placement_requests, _ASK_AGAIN)
        for episode, request in self.placement_requests.items():
            saved_digest = self.placement_request_digests.get(episode)
            digest = bytes.fromhex(saved_digest) if saved_digest is not None else None
            if digest is None or not self._placement_waiting(request) or self._needs_mac_linux_state(request):
                continue
            reply = self._placement_reply(request,
                self.local_hold_holders.get(episode, placement.ResourceHolderUnknown()), keys)
            if isinstance(reply, wire.PlacementWait):
                waits[episode] = PublishedPlacementWait(self.input_event_count, digest, reply)
                waiter = self.waiters.get(episode)
                # Only an ask renews the estimate of a build step after a new build history, also behind the head.
                if waiter is None or not self._build_estimate_expired(waiter.request):
                    self.episode_waits[episode] = episode_wait_line(request, reply)
        return waits

    def _took_places(self) -> dict[str, str]:
        """Name each waiting step whose run took the place of an older run of its unit."""
        requests: list[tuple[wire.Owner | placement.SubmittingOwner, wire.RunIdentity | wire.NoRun]] = [
            (waiting.request.owner, waiting.request.run)
            for waiting in self.waiters.values() if isinstance(waiting.request, wire.AdmitRequest)]
        requests.extend((request.owner, request.run) for request in self.placement_requests.values())
        took: dict[str, str] = {}
        for owner, run in requests:
            if not isinstance(run, wire.RunIdentity):
                continue
            place = self.run_places.get(records.run_owner(run.pid, run.start_time))
            if place is not None and isinstance(line := place.unit_place, status_wire.UnitPlace) and line.took_place:
                took[records.run_owner(owner.pid, owner.start_time)] = line.took_place
        return took

    def reply_bytes(self, reply: wire.Reply, *, version: int = wire.VERSION) -> bytes:
        if version != wire.VERSION:
            return wire.encode_reply(reply, version=version).encode()
        published = self.published
        if isinstance(published, PublishedReplies):
            if reply is published.view:
                if not published.view_bytes:
                    published.view_bytes = wire.encode_reply(reply).encode()
                return published.view_bytes
            if reply is published.explain:
                if not published.explain_bytes:
                    published.explain_bytes = wire.encode_reply(reply).encode()
                return published.explain_bytes
            if isinstance(reply, wire.MineReply) and reply.reading is published.view.reading:
                if not published.mine_bytes:
                    published.mine_bytes = self.reply_bytes(published.view).replace(
                        b'"type":"view","data":{"kind":"ViewReply",',
                        b'"type":"mine","data":{"kind":"MineReply",', 1)
                return published.mine_bytes
        return wire.encode_reply(reply).encode()


    def _save_place(self, request: wire.AdmitRequest | wire.LaunchRequest | wire.PlacementRequest,
                    row: records.Waiter, *, landing: LandingTest | OrdinaryTest | None = None) -> None:
        """Save the place of a waiting step. Without a landing reading, the place keeps its landing mark (List 203)."""
        if isinstance(request, wire.AdmitRequest) and isinstance(request.place, wire.CloudPlace):
            return
        key = _place_key(request.owner, row["since"])
        previous = self.places.get(key)
        run = request.run if isinstance(request, (wire.AdmitRequest, wire.PlacementRequest)) else wire.NO_RUN
        landing_merge = isinstance(landing, LandingTest)
        if landing is None and previous is not None and previous.episode == request.episode:
            landing_merge = previous.landing_merge
        place = replace(waiter_place(row, request.episode, run=run), landing_merge=landing_merge)
        if previous is not None:
            if previous.episode == request.episode:
                place = replace(place, queue_identity=previous.queue_identity, lost_launch_at=previous.lost_launch_at)
            elif previous.move_id:
                self._depart_queue_id(previous.move_id)
        if not place.move_id:
            row["move_id"] = uuid.uuid4().hex
            place = replace(place, move_id=row["move_id"])
        self.places[key] = place
        if isinstance(place.lost_launch_at, float):
            self.lost_move_ids.add(place.move_id)
        kind = request.identity.run_kind
        if (isinstance(kind, placement.MergeTestRun) and isinstance(kind.first, placement.MergeFirst)
                and (previous is None or previous.episode != request.episode)):
            self._record_first_place(place.move_id, row, kind.first)

    def _record_first_place(self, step_key: str, row: records.Waiter, order: placement.MergeFirst) -> None:
        """Record one approved move to place 1 for a new step of a Merge first run. The next pass applies it (List 408)."""
        action = approved_moves.PersonAction(
            uuid.uuid4().hex, approved_moves.MoveRun(step_key, 0, approved_moves.WordsApproval(), 1),
            row.get("unit", ""), order.session, "", self.clock.now(), order.words)
        try:
            approved_moves.save_action(self.state_dir, action)
        except OSError as error:
            # The step keeps its usual place among the merge tests.
            print(f"memory admission: cannot record the Merge first place: {error}", file=sys.stderr, flush=True)
            return
        self.pass_stale = True

    def _pin_lost_run(self, request: wire.PlacementRequest, consumed_at: float) -> None:
        """Insert the existing move ID in the head chain by its first lost authorization."""
        key = _place_key(request.owner, request.since)
        place = self.places[key]
        first_launch = place.lost_launch_at
        if not isinstance(first_launch, float):
            first_launch = float(consumed_at)
        self.places[key] = replace(place, lost_launch_at=first_launch)
        self.lost_move_ids.add(place.move_id)
        order = self._move_group(self._full_queue_ids(), place.move_id)
        rank = (first_launch, place.since, place.owner.pid)
        earlier = {item.move_id for item in self.places.values() if item.move_id and isinstance(item.lost_launch_at, float)
                   and (item.lost_launch_at, item.since, item.owner.pid) < rank}
        destination = queue_anchor_at(order, sum(member in earlier for member in order))
        _, self.queue_pins = move_queue_pin(order, self.queue_pins, place.move_id, destination)

    def _hand_queue_id(self, kept_id: str, wait_id: str) -> None:
        """Give the kept place's pin and its followers' anchors to the wait that took the place."""
        pins = {pin.row_id: pin.anchor for pin in self.queue_pins}
        if not wait_id or wait_id in pins:
            self._depart_queue_id(kept_id)
            return
        if kept_id in self.moves.moves:
            moves = self.moves.moves.copy()
            moves[wait_id] = moves.pop(kept_id)
            self.moves = replace(self.moves, moves=moves)
        kept_anchor, taker = QueueRowAnchor(kept_id), QueueRowAnchor(wait_id)
        self.queue_pins = tuple(QueuePin(wait_id if member == kept_id else member,
                                         taker if anchor == kept_anchor else anchor)
                                for member, anchor in pins.items())

    def _depart_queue_id(self, row_id: str) -> None:
        self.lost_move_ids.discard(row_id)
        if not self.queue_pins:
            return
        pins = {pin.row_id: pin.anchor for pin in self.queue_pins}
        departed = QueueRowAnchor(row_id)
        anchor = pins.pop(row_id, None)
        if anchor is None:
            if departed not in pins.values():
                return
            order = self._move_group(self._full_queue_ids(), row_id)
            index = order.index(row_id)
            anchor = queue_anchor_at(order, index)
        self.queue_pins = tuple(QueuePin(member, anchor if previous == departed else previous)
                                for member, previous in pins.items())

    def _end_move(self, waiting: WaitingAdmission) -> None:
        self._clear_wait_rank(waiting.request.owner, waiting.row["since"], waiting.request.episode)

    def _clear_wait_rank(self, owner: wire.Owner, since: float, episode: str) -> None:
        key = _place_key(owner, since)
        place = self.places.get(key)
        if place is not None and place.episode == episode and place.move_id:
            self._depart_queue_id(place.move_id)
            self.places[key] = replace(place, move_id="")
            if (waiting := self.waiters.get(episode)) is not None:
                _ = waiting.row.pop("move_id", None)

    def _end_placement_rank(self, request: wire.PlacementRequest) -> None:
        waiting = self.waiters.get(request.episode)
        if waiting is not None:
            self._end_move(waiting)
        else:
            self._clear_wait_rank(wire.Owner(request.owner.pid, request.owner.start_time), request.since,
                                  request.episode)


    def _wait_snapshot(self, waiting: WaitingAdmission, decision: records.AdmissionDecision,
                       inputs: records.QueueInputs, config: records.MemoryConfig,
                       reason: records.WaitReason, holder: WaitHolder, head_label: str,
                       head_need: int, blocker_phrase: str, aws: records.AwsGateRefusal) -> AdmissionWaitSnapshot:
        return AdmissionWaitSnapshot(decision, waiting.request.profile.peak, inputs.running,
            inputs.host.available if isinstance(inputs.host, records.HostMemory) else 0,
            waiting.request.profile.repo, waiting.request.profile.step, config.policy, config.diagnostics,
            head_need if not isinstance(decision.order_hold, records.NoOrderHold) else 0, head_label, reason, holder,
            blocker_phrase=blocker_phrase, aws_gate_refusal=aws)

    def _drain_lifecycle(self) -> None:
        """Publish saved lifecycle facts after each durable state transition."""
        while self.lifecycle_outbox:
            pending = self.lifecycle_outbox[0]
            if isinstance(pending, PendingAdmission):
                record = self.reservations[pending.episode]
                admitted_at = datetime.fromisoformat(record.admitted_at).timestamp()
                event: gate.AdmittedEvent = {
                    **gate.lifecycle_event(gate.queue_life_identity(record.queue_waiter), "admitted", record.reservation_id),
                        "reservation_id": record.reservation_id, "repo": record.repo,
                        "admitted_at": admitted_at, "need": record.need, "need_source": pending.need_source,
                        "is_head": pending.is_head,
                        "wait_seconds": pending.wait_seconds,
                }
                if isinstance(pending.passed, gate.PassedRows):
                    event["passed"] = pending.passed
                if (memory_fit := pending.memory_fit) is not None:
                    event.update(room=memory_fit.room, loan=memory_fit.loan, fit=memory_fit.fit)
                if not isinstance(pending.aws_gate_refusal, records.NoAwsGateRefusal):
                    event["aws_gate_state"] = records.aws_gate_state_text(pending.aws_gate_refusal)
                gate.append_queue_time(self.state_dir, {**cast(dict[str, object], codec.snapshot_value(event)),
                                       "landing_merge": record.landing_merge}, admitted_at)
                self.fault("after_admitted_append")
            else:
                left: gate.LeftEvent = {
                    **gate.lifecycle_event(pending.identity, "left", pending.episode + ":" + pending.reason),
                    "reason": pending.reason, "ended_at": pending.ended_at,
                }
                gate.append_queue_time(self.state_dir, {**cast(dict[str, object], codec.snapshot_value(left)),
                    "landing_merge": pending.landing_merge}, pending.ended_at)
                self.fault("after_left_append")
            self.lifecycle_outbox = self.lifecycle_outbox[1:]

    def _record_left(self, episode: str, identity: records.QueueLifeIdentity, reason: gate.LeftReason,
                     landing_merge: bool) -> None:
        self.lifecycle_outbox = (*self.lifecycle_outbox,
            PendingLeft(identity, episode, reason, self.clock.now(), landing_merge))

    def _freeze_test_phase_need(self, record: ReservationRecord, config: records.MemoryConfig,
                                share_percent: int) -> ReservationRecord:
        if record.step != "nextest":
            return record
        need = gate.test_phase_need(reservation_row(record), self.host,
            datetime.fromtimestamp(self.clock.now(), UTC), self.state_dir,
            history_path=self.state_dir / "anon_peaks.jsonl", config=config, share_percent=share_percent)
        return replace(record, test_phase_need=need)

    def _prepare_admission(self, waiting: WaitingAdmission, now: float, config: records.MemoryConfig,
                           share_percent: int, cargo_folder: placement.CargoFolder | placement.NoCargoFolder
                           ) -> ReservationRecord | wire.LaunchAdmitted:
        request, profile = waiting.request, waiting.request.profile
        if isinstance(request, wire.LaunchRequest):
            return wire.LaunchAdmitted(profile.peak.bytes, profile.peak.source)
        stem = gate.reservation_stem(self.state_dir, request.owner.pid, request.owner.start_time, int(now * 1_000_000_000))
        # The episode disambiguates grants at the same clock tick after release.
        while any(record.path == str(stem) for record in self.reservations.values()):
            stem = stem.with_name(stem.name + "0")
        if profile.step == "build":
            shape = build_shape(list(request.argv)).key
        elif profile.step == "gate":
            shape = gate.gate_shape(request.argv)
        else:
            shape = ""
        cloud = isinstance(request.place, wire.CloudPlace)
        queue_waiter = records.stored_waiter(waiting.row)
        _ = queue_waiter.pop("move_id", None)
        plan_ended = False
        if isinstance(request.plan, records.StepPlan) and isinstance(request.run, wire.RunIdentity):
            queue_waiter["order_since"] = self._order_since(queue_waiter["since"], request.run,
                                                          records.waiter_job_start(queue_waiter))
            plan_ended = records.run_owner(request.run.pid, request.run.start_time) in self.ended_step_plans
        # The row need is the profile need, raised to the killed peak for a retry after a memory stop.
        record = ReservationRecord(request.episode, str(stem), request.owner, 0 if cloud else waiting.row["need"],
            profile.repo, profile.step, profile.worktree, store.utc_iso(now), request.sidecar,
            request.test_width, request.call, stem.name, queue_waiter,
            profile.repository.key if isinstance(profile.repository, records.RepositoryIdentity) else "",
            profile.scope, step_estimator.test_package(list(request.argv)), tuple(step_estimator.test_filters(list(request.argv))),
            shape, run=request.run, place=request.place, cargo_folder=cargo_folder,
            gate_job=waiting.row.get("job", GATE_JOB_NOT_RECORDED), trace_sampling=request.trace_sampling,
            plan=request.plan, plan_ended=plan_ended, landing_merge=isinstance(waiting.landing, LandingTest),
            cargo_profile=step_estimator.test_cargo_profile(request.argv))
        self.writes.register(record)
        if cloud:
            return record
        if isinstance(request.run, wire.RunIdentity):
            record = replace(record, slot_staff=step_staff(record.queue_waiter, self.host))
        return self._freeze_test_phase_need(record, config, share_percent)

    def _step_ssh_attempts_proved_no_start(self, admission: ReservationRecord) -> bool:
        owner = placement.SubmittingOwner(self.host, admission.owner.pid, admission.owner.start_time)
        attempts = tuple(saved for saved in self.assignments.values()
            if saved.assignment.episode == admission.episode and saved.assignment.owner == owner
            and saved.assignment.since == admission.queue_waiter["since"]
            and saved.assignment.destination.provider != "local"
            and isinstance(saved.permission, placement.PermissionConsumed))
        return bool(attempts) and all(_ssh_attempt_proved_no_start(saved) for saved in attempts)

    def _save_gate_rank(self, admission: ReservationRecord, move_id: str) -> None:
        run = admission.run
        row = admission.queue_waiter
        if (not move_id or not isinstance(run, wire.RunIdentity) or not isinstance(admission.place, wire.LocalPlace)
                or row.get("step") not in ("gate", "test-affected")):
            return
        key = records.run_owner(run.pid, run.start_time)
        rank = self.run_places.get(key)
        if rank is None or rank.first_owner != admission.owner or (rank.move_id and rank.repository):
            return
        line = rank.unit_place
        if rank.since != row["since"]:
            if not isinstance(line, status_wire.UnitPlace) or line.took_place == "":
                return
            if line.reservations != 0:
                if (line.reservations != 1 or not isinstance(line.first_status, status_wire.NoFirstStatus)
                        or line.first_step != _local_step(admission).key
                        or not self._step_ssh_attempts_proved_no_start(admission)):
                    return
        self.run_places[key] = replace(rank, move_id=rank.move_id or move_id,
                                      repository=rank.repository or row.get("repository_name", admission.repo))

    def _gate_gap_start(self, admission: ReservationRecord, now: float) -> str | None:
        """Describe a local grant during an older gate's existing memory gap."""
        run = admission.run
        if not self.slots or not isinstance(run, wire.RunIdentity) or not isinstance(admission.place, wire.LocalPlace):
            return None
        current = self.run_places.get(records.run_owner(run.pid, run.start_time))
        if current is None:
            return None
        active = {record.run for record in self.reservations.values()}
        current_order = (current.since, current.first_owner.pid)
        older: wire.RunPlace | None = None
        for slot in self.slots.values():
            gap = gate.between_steps(slot)
            if not gate.slot_in_force(gap, now):
                continue
            rank = self.run_places.get(records.run_owner(gap.run.pid, gap.run.start_time))
            if rank is None or not rank.move_id or not rank.repository or rank.run in active:
                continue
            order = (rank.since, rank.first_owner.pid)
            if order < current_order and (older is None or order < (older.since, older.first_owner.pid)):
                older = rank
        if older is None:
            return None
        return (f"memory admission: run {run.pid}:{run.start_time} started in the gate gap of "
                f"{older.run.pid}:{older.run.start_time} for {older.repository} on {self.host}")

    def _admit(self, waiters: list[WaitingAdmission], config: records.MemoryConfig, share_percent: int, *,
               cargo_folder: placement.CargoFolder | placement.NoCargoFolder, slots_used: int,
               verify_slots: Mapping[str, VerifyRunSlot], room: int | None = None, loan: int | None = None) -> None:
        now = self.clock.now()
        prepared = [self._prepare_admission(waiting, now, config, share_percent, cargo_folder) for waiting in waiters]
        replies: list[wire.Admitted | wire.LaunchAdmitted] = []
        gap_starts: list[str] = []
        providers = _provider_configuration()
        for waiting, admission in zip(waiters, prepared, strict=True):
            request = waiting.request
            if isinstance(admission, wire.LaunchAdmitted):
                reply: wire.Admitted | wire.LaunchAdmitted = admission
                self.ledger[request.episode] = ReplayEntry(reply, now)
            else:
                # The local walk describes only local starts.
                result, inputs = self.last_result, self.last_inputs
                started = records.waiter_owner(waiting.row)
                candidate: gate.QueuedHead | gate.NoQueuedHead = gate.NoQueuedHead()
                passed: gate.PassedRows | gate.PassedNotRecorded = gate.PassedNotRecorded()
                if (isinstance(admission.place, wire.LocalPlace)
                        and isinstance(result, gate.PassResult) and isinstance(inputs, records.QueueInputs)):
                    candidate = result.policy.queued_head
                    passed = gate.passed_rows(result.policy.walk, started, inputs.pending_remote_starts)
                source = request.profile.peak.source
                memory_fit = None
                if room is not None and loan is not None:
                    memory_fit = AdmissionFit(room, loan, "free" if admission.need <= room - loan else "loan")
                aws = (self._aws_gate_refusal(request.episode, request.identity.gate_targets, providers, slots_used)
                       if isinstance(admission.place, wire.LocalPlace) else records.NoAwsGateRefusal())
                self.lifecycle_outbox = (*self.lifecycle_outbox, PendingAdmission(request.episode, source,
                    isinstance(candidate, gate.QueuedHead) and records.waiter_owner(candidate.waiter) == started,
                    max(0.0, now - waiting.row["since"]), passed, memory_fit, aws))
                if (line := self._gate_gap_start(admission, now)) is not None:
                    gap_starts.append(line)
                self._save_gate_rank(admission, waiting.row.get("move_id", ""))
                slot = verify_slots.get(started)
                admission = replace(admission, verify_slot=VerifySlotGrant(slot.key) if slot is not None else NoVerifySlot())
                self.reservations[request.episode] = admission
                if isinstance(request, wire.AdmitRequest):
                    if isinstance(admission.place, wire.LocalPlace):
                        self._granted(request.run, _local_step(admission))
                    self._end_plan_slots(request.run, request.plan)
                if slot is not None:
                    current = self.verify_run_slots.get(slot.key)
                    if current is None:
                        self.verify_run_slots[slot.key] = replace(slot,
                            use=PendingVerifyGrants(frozenset({admission.reservation_id})))
                        self._watch_owner(slot.owner)
                        self._match_remote_verify_slot(slot)
                    elif isinstance(current.use, PendingVerifyGrants):
                        self.verify_run_slots[slot.key] = replace(current,
                            use=PendingVerifyGrants(current.use.reservations | {admission.reservation_id}))
                for key, slot in list(self.slots.items()):
                    if isinstance(slot, records.ContinuationSlot) and slot.owner == records.waiter_owner(waiting.row):
                        del self.slots[key]
                stem = Path(admission.path)
                reply = wire.Admitted(stem.name, admission.need, source, str(stem.with_suffix(".max")),
                    str(stem.with_suffix(".wave")), {} if isinstance(admission.place, wire.CloudPlace)
                    else gate.sampling_context(reservation_row(admission)),
                    wire.CleanupTiming(config.silence_seconds, config.reconnect_seconds))
                self.ledger[request.episode] = ReplayEntry(reply, LiveGrant())
                self._watch_owner(request.owner)
            self._save_place(request, waiting.row, landing=waiting.landing)
            self._stage_source_refusal_clear(request, now)
            if isinstance(admission, wire.LaunchAdmitted):
                self._end_move(waiting)
            replies.append(reply)
        first = waiters[0].request
        if (isinstance(first, wire.AdmitRequest) and isinstance(first.place, wire.CloudPlace)
                and isinstance(group := first.place.group, status_wire.CloudGroup)):
            del self.pending_cloud_groups[group.key]
            self._prune_watches()
        # Save every grant before sending any reply for the group.
        self.persist()
        for line in gap_starts:
            print(line, file=sys.stderr, flush=True)
        for waiting, reply in zip(waiters, replies, strict=True):
            request = waiting.request
            if isinstance(reply, wire.Admitted) and isinstance(request, wire.AdmitRequest) and isinstance(
                    self.system_reader, OperatingSystemReader):
                submitted = self.placement_requests.get(request.episode)
                command = submitted.constraints.command if submitted is not None else ()
                self.system_reader.register_trace(self.reservations[request.episode], request.argv, self.host, now, command)
            self._remove_waiter(waiting, reply)

    def _end(self, episode: str, ending: ReservationEnding) -> None:
        record = self.reservations[episode]
        self.input_event_count += 1
        started = isinstance(ending, CallerRelease)
        if not started and "verify" in record.queue_waiter and record.sidecar:
            try:
                started = bool(Path(record.sidecar).read_text().strip())
            except FileNotFoundError:
                pass
        if started:
            self._finish_verify_grant(record.reservation_id, started=True)
        record = replace(record, ending=ending)
        self.reservations[episode] = record
        # The finalization intent save also writes this ending. A stop before that save leaves no ending:
        # a live caller repeats its release, and a gone caller's step ends as owner_gone.
        try:
            row = reservation_row(record)
            if isinstance(ending, (OwnerExited, NotEnding, LocalGrantReturned)):
                lifetime = self._lifetime(record)
                if isinstance(lifetime, gate.PopulatedStepScope):
                    self._finish_verify_grant(record.reservation_id, started=True)
                    self.persist()
                    self._watch_scope(lifetime, episode)
                    return
                self._clear_wait_rank(record.owner, record.queue_waiter["since"], episode)
            elif isinstance(ending, CallerRelease) and episode not in self.placement_requests:
                self._clear_wait_rank(record.owner, record.queue_waiter["since"], episode)
            ended_at = (step_estimator.epoch(record.finalization["ended_at"])
                        if isinstance(record.finalization, dict) else self.clock.now())
            if isinstance(self.system_reader, OperatingSystemReader):
                self.system_reader.release_trace(record, ending, ended_at)
            if record.episode.startswith("uid:"):
                self._sample_runner(record, 0, ended_at)
            self.progress_history.finish(record.reservation_id, ended_at, ended_at - step_estimator.HISTORY_DAYS * 86400)
            if record.sidecar:
                self.progress_captures.remove(Path(record.sidecar))
            path = Path(record.path)
            outcome, status, end_kind = finalization_outcome(ending)
            if isinstance(ending, TokenWaiting):
                row_waiter = record.queue_waiter.copy()
                row_waiter["token_left_at"] = ending.left_at
                key = _place_key(record.owner, row_waiter["since"])
                place = self.places.get(key)
                if place is not None:
                    if place.episode == record.episode and place.move_id:
                        row_waiter["move_id"] = place.move_id
                    if isinstance(place.lost_launch_at, float):
                        self.lost_move_ids.discard(place.move_id)
                self.places[key] = replace(waiter_place(row_waiter, record.episode, run=record.run),
                    landing_merge=record.landing_merge)
            _ = gate.finalize_reservation(path, row, outcome, datetime.fromtimestamp(ended_at, UTC), status,
                intents=StateIntents(self.reservations, self._advance_build_history, episode, self.persist, self.fault,
                                    self.places, RegisteredServiceWrites(self.writes),
                                    retire_verify_grant=self._retire_verify_grant,
                                    forget_lost_move=self.lost_move_ids.discard),
                end_kind=end_kind, landing_merge=record.landing_merge)
        except Exception:
            # A release that fails before its intent save keeps its ending, so a restart finishes the step.
            self.persist()
            raise
        if ((started or not isinstance(ending, LocalGrantReturned))
                and (record.step != "doc" or isinstance(record.plan, records.StepPlan))
                and isinstance(record.place, wire.LocalPlace) and isinstance(record.run, wire.RunIdentity)
                and not (isinstance(ending, TokenWaiting) and isinstance(record.plan, records.StepPlan))
                and not record.plan_ended and self._run_alive(record.run)):
            if isinstance(record.slot_staff, records.NoEndedStepStaff):
                row["slot_staff"] = step_staff(record.queue_waiter, self.host)
            config = self.last_usable_configuration
            timing = config.policy if isinstance(config, records.MemoryConfig) else gate.LegacyGapUnavailable()
            slot = gate.ended_step_slot(row, ended_at, timing,
                retry=isinstance(ending, (FirstStepHandOff, TokenWaiting))
                    or isinstance(ending, ReleaseStatus) and ending.status == 137)
            if isinstance(slot, records.BetweenStepsSlot):
                if isinstance(ending, FirstStepHandOff) and isinstance(slot.lifetime, records.PlannedHold):
                    slot = replace(slot, first_step_handoff=True)
                self.slots[slot.reservation] = slot
        self._prune_watches()
        self._prune_host_evidence()
        for key, entry in list(self.ledger.items()):
            if entry.reservation == record.reservation_id:
                self.ledger[key] = replace(entry, ended_at=self.clock.now())
        previous = self.ledger.get(episode)
        if previous is not None:
            self.ledger[episode] = replace(previous, ended_at=self.clock.now())
        if isinstance(ending, (ReleaseStatus, FirstStepHandOff, TokenWaiting)):
            self.ledger[ending.request_id] = ReplayEntry(wire.Ok(), self.clock.now())
        self.persist()

    @staticmethod
    def _placement_settings(request: wire.PlacementRequest,
                            destination: placement.PlacementDestination) -> placement.ProviderSettings:
        return next((candidate.settings for candidate in request.constraints.candidates
                     if candidate.destination == destination), placement.ConfiguredProviderSettings())

    def host_evidence_key(self, request: wire.PlacementRequest,
                          destination: placement.PlacementDestination) -> placement.HostEvidenceKey:
        settings = self._placement_settings(request, destination)
        with conf.report_key_changes():
            generation = _provider_configuration().generation(destination.target, settings)
        switch_check = (target_config.MacSwitchCheck.AT_LAUNCH_PERMISSION
                        if self._replaces_lost_mac_attempt(request, destination)
                        else target_config.MacSwitchCheck.BEFORE_CLAIM)
        return placement.HostEvidenceKey(destination, request.constraints.session,
            request.constraints.command, generation, request.constraints.repository,
            request.constraints.package, request.profile.step, settings,
            request.owner if destination.provider in ("local", "mac", "ssh") else placement.NoLocalHoldOwner(),
            request.constraints.command_kind, mac_switch_check=switch_check, aws_only=request.constraints.aws_only,
            mac_berth_installer=destination.target == "mac" and self._is_mac_berth_installer(request))

    def _host_probe_timeout(self, key: placement.HostEvidenceKey) -> float:
        if key.destination.provider == "local":
            return 0.0
        if key.destination.provider == "scaler":
            # The AWS reading reads the spend ledger and can call AWS, so it lives for the AWS call limit.
            return _aws_call_limit()
        if is_mac_linux_guest(key.destination):
            from scripts.build_targets.mac_linux import GUEST_REF_TIMEOUT_SECONDS

            return GUEST_REF_TIMEOUT_SECONDS
        with conf.report_key_changes():
            configuration = _provider_configuration()
            target = configuration.target(key.destination.target, key.settings)
            if isinstance(target, target_config.SshTarget):
                settings = configuration.read(target.settings)
                if key.destination.provider == "ssh":
                    transport = configuration.transport(target)
                    if isinstance(transport, BoxTransport):
                        return settings.number("api_timeout_s")
                return settings.number("probe_timeout_s")
            file = key.settings.path if isinstance(key.settings, placement.ExplicitProviderSettings) else "mac_test"
            return configuration.read(file).number("probe_timeout_s")

    def publish_host_evidence(self, evidence: placement.HostEvidence) -> None:
        self._schedule_pass()
        self.host_observations[evidence.key] = evidence
        self.pass_stale = True
        reader = self.host_readers.get(evidence.key)
        if reader is not None:
            reader.publish(evidence)
        try:
            os.eventfd_write(self.reading_events, 1)
        except OSError:
            pass

    def host_evidence(self, key: placement.HostEvidenceKey) -> placement.HostEvidence:
        reader = self.host_readers.get(key)
        evidence = (reader.latest if reader is not None else self.host_observations.get(key,
                    placement.HostEvidenceUnavailable(key, self.clock.now(), "not read")))
        if isinstance(evidence, placement.FreshHostEvidence):
            try:
                lifetime = self._evidence_lifetime(key)
            except (OSError, ValueError) as error:
                return placement.HostEvidenceUnavailable(key, evidence.observed_at, str(error))
            if self.clock.now() - evidence.observed_at > lifetime:
                return placement.StaleHostEvidence(key, evidence.observed_at, "provider evidence expired")
            if key.destination.provider == "mac" and isinstance(evidence.eligibility, placement.AllowedHost):
                floor = self._mac_key_floor(key)
                with self.mac_recovery_lock:
                    if reason := self._mac_berth_hold(key.destination, key.mac_switch_check,
                                                      installer=key.mac_berth_installer):
                        return replace(evidence, eligibility=placement.TemporaryExclusion(reason))
                    if self._mac_disk_excluded(key.destination.host, floor):
                        return replace(evidence, eligibility=placement.TemporaryExclusion("disk"))
        return evidence

    def _mac_key_floor(self, key: placement.HostEvidenceKey) -> float | None:
        """Read the floor from the settings for this evidence key."""
        if key.destination.host not in self.mac_disk_shortages:
            return None
        with conf.report_key_changes():
            try:
                configuration = _provider_configuration()
                target = configuration.target(key.destination.target, key.settings)
                if isinstance(target, records.UnregisteredTarget):
                    return None
                source = target.settings if isinstance(target, target_config.SshTarget) else "mac_test"
                return configuration.read(source).number("free_floor_gib")
            except (OSError, ValueError):
                return None

    def _mac_disk_excluded(self, host: str, floor: float | None) -> bool:
        """Check the last reading after recovery with the mac_recovery_lock held."""
        shortage = self.mac_disk_shortages.get(host)
        return (shortage is not None and (host in self.mac_disk_recoveries or floor is None
                or isinstance(shortage.reading, NoMacDiskReading) or shortage.reading.free_gib < floor))

    def _refresh_host_observations(self) -> None:
        """Apply worker evidence on the loop thread and invalidate queue read snapshots."""
        for key, reader in self.host_readers.items():
            evidence = reader.latest
            if evidence != self.host_observations.get(key):
                self.host_observations[key] = evidence
                self.pass_stale = True

    def _evidence_lifetime(self, key: placement.HostEvidenceKey) -> float:
        """Return how long one probe can take: a waiting pass plus the probe time limit.

        A natedev reading lives two waiting passes, because its next read starts one waiting pass after it ends.
        A shorter life expires before each new reading, and a pass in that gap starts nothing on natedev.
        Each pass also reads the natedev holds itself (_local_hold_reasons), so a new hold stops a start at once.
        """
        reader = self.host_readers.get(key)
        timeout = (self._waiting_pass_interval() if key.destination.provider == "local" else
                   reader.timeout if reader is not None else self._host_probe_timeout(key))
        return self._waiting_pass_interval() + timeout

    def _waiting_pass_interval(self) -> float:
        configuration = self.last_usable_configuration
        return configuration.waiting_pass_seconds if isinstance(configuration, records.MemoryConfig) else 0.0

    def _decline_wait_seconds(self) -> float:
        configuration = self.last_usable_configuration
        return configuration.remote_decline_wait_seconds if isinstance(configuration, records.MemoryConfig) else 0.0

    def _request_host_evidence(self, request: wire.PlacementRequest,
                               destination: placement.PlacementDestination, keys: PlacementEvidenceKeys | None = None
                               ) -> placement.HostEvidence | placement.EvidenceNeeded:
        key = self._placement_evidence_key(request, destination, keys)
        if isinstance(key, placement.EvidenceNeeded):
            _ = self.placement_host_keys.pop((request.episode, destination), None)
            return key
        with conf.report_key_changes():
            try:
                evidence = self._request_target_evidence(request, key)
                # The evidence key omits step facts. Keep the shared claims and apply the rule to this request only.
                if isinstance(evidence, placement.FreshHostEvidence) and (exclusion := _macos_exclusion(request, destination.target)):
                    return replace(evidence, eligibility=exclusion)
                return evidence
            except conf.Unusable as error:
                return placement.HostEvidenceUnavailable(key, self.clock.now(), str(error))

    def _request_target_evidence(self, request: wire.PlacementRequest,
                                 key: placement.HostEvidenceKey) -> placement.HostEvidence:
        destination = key.destination
        self.placement_host_keys[(request.episode, destination)] = key
        if is_mac_linux_guest(destination):
            return self._request_mac_linux_evidence(request, key)
        if destination.provider == "local" and not self.background_local_evidence:
            try:
                return self.host_probe(key)
            except Exception as error:
                return placement.HostEvidenceUnavailable(key, self.clock.now(), str(error))
        self.host_requests[key] = request
        current = self.host_evidence(key)
        if isinstance(current, placement.FreshHostEvidence):
            return current
        if isinstance(self.last_usable_configuration, records.MemoryConfig):
            _ = self._host_evidence_reader(key, self.last_usable_configuration.waiting_pass_seconds)
        return self.host_evidence(key)

    def _request_mac_linux_evidence(self, request: wire.PlacementRequest,
                                    key: placement.HostEvidenceKey) -> placement.HostEvidence:
        from scripts.build_targets import mac_linux
        from scripts.mac_test import claim_state, mac_test

        now = self.clock.now()
        if (any(_holds_consumed_guest_slot(saved) for saved in self.assignments.values())
                or any(is_mac_linux_guest(self.assignments[attempt].assignment.destination)
                       for episode, attempt in self.current_assignments.items() if episode != request.episode)):
            return placement.FreshHostEvidence(key, now, "", placement.TemporaryExclusion("busy"))
        backoff = mac_linux_backoff(now, key=key)
        if isinstance(backoff, placement.TemporaryExclusion):
            return placement.FreshHostEvidence(key, now, "", backoff)
        try:
            block = mac_test.blocking_claim_block(
                mac_test.state_paths(), key.session, self.owner_lineage(key.local_hold_owner))
        except claim_state.StateReadError as error:
            return placement.FreshHostEvidence(key, now, "", placement.TemporaryExclusion(
                f"The guest block file is unreadable. {error}"))
        if not isinstance(block, mac_test.NoMacBlock):
            return placement.FreshHostEvidence(key, now, "", placement.TemporaryExclusion("blocked"))
        self.host_requests[key] = request
        lifetime = self._evidence_lifetime(key)

        def check(current: placement.HostEvidence) -> placement.HostEvidence:
            if not isinstance(current, placement.FreshHostEvidence):
                return current
            if now - current.observed_at > lifetime:
                return placement.StaleHostEvidence(key, current.observed_at, "provider evidence expired")
            if (current.observed_at <= backoff.failed_at
                    or current.eligibility == placement.TemporaryExclusion("mac_linux_backoff")):
                return placement.StaleHostEvidence(key, current.observed_at, "mac_linux_reading_required")
            return current

        existing = self.host_readers.get(key)
        current = check(existing.latest if existing is not None else self.host_observations.get(key,
            placement.HostEvidenceUnavailable(key, now, "not read")))
        if isinstance(current, placement.FreshHostEvidence):
            return current
        if isinstance(self.last_usable_configuration, records.MemoryConfig):
            reader = self._host_evidence_reader(key, self.last_usable_configuration.waiting_pass_seconds)
            try:
                guest = mac_linux.read_ssh_identity(conf.read(backoff.target.settings))
            except (mac_linux.GuestUnavailable, OSError, ValueError):
                return current
            latest, result = reader.worker.guest_evidence(key, guest, check)
            if isinstance(latest, placement.FreshHostEvidence):
                return latest
            if guest.ssh_hops[1] == key.destination.host and result is GuestProbeResult.NO_ANSWER:
                return placement.FreshHostEvidence(key, now, "", placement.TemporaryExclusion(MAC_LINUX_NO_ANSWER))
        return current

    def _placement_evidence_key(self, request: wire.PlacementRequest,
                                destination: placement.PlacementDestination, keys: PlacementEvidenceKeys | None = None
                                ) -> placement.HostEvidenceKey | placement.EvidenceNeeded:
        identity = (request.episode, destination)
        if keys is not None and identity in keys:
            return keys[identity]
        try:
            key: placement.HostEvidenceKey | placement.EvidenceNeeded = self.host_evidence_key(request, destination)
        except (OSError, ValueError) as error:
            key = placement.EvidenceNeeded(str(error))
        if keys is not None:
            keys[identity] = key
        return key

    def _host_evidence_reader(self, key: placement.HostEvidenceKey, interval: float) -> HostEvidenceReader:
        """Keep host and dispatch readings on the same target worker."""
        if key not in self.host_readers:
            timeout = self._host_probe_timeout(key)
            previous = self.host_observations.get(key)
            target = (key.destination.provider, key.destination.target)
            with self.mac_recovery_lock:
                reader = self.host_targets.get(target)
                if reader is None:
                    reader = HostEvidenceWorker(key, lambda current: self.host_probe(current), self.clock,
                        self.reading_events, interval, timeout=timeout, launch_gate=self.capture_launch_gate)
                    self.host_targets[target] = reader
                else:
                    reader.request(key, timeout)
            self.host_readers[key] = HostEvidenceReader(key, reader, timeout)
            if previous is not None:
                reader.seed_cached_evidence(previous)
        return self.host_readers[key]

    def _scaler_reading(self, target: str, mode: SuiteMode, daily_limit: DailyLimitScope, pin: GatePin) -> ScalerReading:
        """Read AWS availability at most once in each waiting pass for all scaler keys of the target, mode, scope and pin.

        Each key of a waiting AWS run has its own probe. One reading costs seconds of CPU, so the keys share it.
        A shared reading keeps its start time, so its evidence expires as if each key had read it.
        A run outside the daily limit gets the reading of its own scope, and a pinned run reads only its pinned rows.
        """
        shared = (target, mode, type(daily_limit), pin)
        reading = self.scaler_readings.get(shared)
        if reading is None or self.clock.now() - reading.finished_at >= self._waiting_pass_interval():
            started_at = self.clock.now()
            eligibility = self.scaler_reader.read(mode, daily_limit, pin)
            reading = ScalerReading(started_at, self.clock.now(), eligibility)
            self.scaler_readings[shared] = reading
        return reading

    def read_provider_evidence(self, key: placement.HostEvidenceKey) -> placement.HostEvidence:
        """Read provider evidence without replacing the transport hook."""
        return self._read_host_evidence(key)

    def _read_host_evidence(self, key: placement.HostEvidenceKey) -> placement.HostEvidence:
        """Report unavailable settings or claims for the affected target."""
        from scripts.mac_test.claim_state import ClaimStateUnreadable

        if self.closing.is_set():
            return placement.HostEvidenceUnavailable(key, self.clock.now(), "The service is closing.")
        with conf.report_key_changes():
            try:
                return self._read_target_evidence(key)
            except (conf.Unusable, ClaimStateUnreadable) as error:
                return placement.HostEvidenceUnavailable(key, self.clock.now(), str(error))

    def _begin_mac_backoff_probe(self, target: str) -> bool:
        """Allow one recovery probe per target in each waiting pass interval."""
        from scripts.mac_test import eligibility

        if not isinstance(eligibility.read_backoff(time.time(), target), eligibility.ActiveBackoff):
            return False
        with self.mac_recovery_lock:
            if self.clock.monotonic() < self.mac_recovery_retry_at.get(target, 0):
                return False
            self.mac_recovery_retry_at[target] = float("inf")
            return True

    def _is_mac_berth_installer(self, request: wire.PlacementRequest, *, peer: int | None = None) -> bool:
        """Identify the exact install that this service started."""
        if request.constraints.command_kind != "install" or request.owner.host != self.host:
            return False
        from scripts.mac_test import offload

        if request.constraints.command != offload.CARGO_BERTH_REFRESH_COMMAND:
            return False
        with self.mac_recovery_lock:
            install = self.mac_berth_install
        if install is None or not install.controller.owns_capture(request.owner.pid):
            return False
        if peer is None:
            return True
        owner = wire.RunIdentity(request.owner.pid, request.owner.start_time)
        return named_machines.run_on_chain(owner, peer, proc=Path("/proc"))

    def _mac_berth_hold(self, destination: placement.PlacementDestination,
                        switch_check: target_config.MacSwitchCheck, *, installer: bool = False) -> str:
        """Read the Mac install hold with the recovery lock held."""
        if installer:
            return ""
        pending = self.mac_berth_return
        if pending is None or destination.target != "mac":
            return ""
        # The off switch permits an interrupted Mac run to recover.
        if pending.reason == "off" or switch_check is target_config.MacSwitchCheck.AT_LAUNCH_PERMISSION:
            enabled = target_config.target_enabled(_provider_configuration().read("build_targets"), "mac")
            if not enabled and switch_check is target_config.MacSwitchCheck.AT_LAUNCH_PERMISSION:
                return ""
            if enabled and pending.reason == "off":
                return MAC_BERTH_INSTALL_PENDING
        return pending.reason

    @property
    def mac_off_readings(self) -> dict[str, MacOffReading]:
        """The saved part of the watch of each Mac with its switch off."""
        return {name: watch.reading for name, watch in self.mac_off_watches.items() if isinstance(watch.reading, MacOffReading)}

    def _observe_mac_switch(self) -> None:
        with suppress(conf.Unusable):
            registry = conf.read("build_targets")
            for name in target_config.macos_names(registry):
                if target_config.target_enabled(registry, name):
                    if self.watch_mac_return:
                        self._clear_mac_off_watch(name)
                elif name == target_config.MAC_TARGET:
                    self._mark_mac_berth_return("off")

    def _clear_mac_off_watch(self, name: str) -> None:
        watch = self.mac_off_watches.pop(name, None)
        if watch is not None and watch.probe is not None and not watch.probe.result.done():
            # Keep the probe until its thread ends. Its result does not count.
            self.mac_off_watches[name] = MacOffWatch(probe=watch.probe, probe_discarded=True)

    def _check_mac_off_probes(self) -> dict[str, MacOffReading]:
        """Return the alert that is due for each Mac that answers again while its switch is off."""
        try:
            names = target_config.macos_names(_provider_configuration().read("build_targets"))
        except (OSError, ValueError):
            return {}
        for name in self.mac_off_watches.keys() - set(names):
            self._clear_mac_off_watch(name)
        returned = {name: self._check_mac_off_probe(name) for name in names}
        return {name: reading for name, reading in returned.items() if reading is not None}

    def _check_mac_off_probe(self, name: str) -> MacOffReading | None:
        """Collect the result and start the next due probe outside the loop."""
        from scripts.mac_test import eligibility, offload

        try:
            configuration = _provider_configuration()
            registry = configuration.read("build_targets")
            if target_config.target_enabled(registry, name, missing=conf.UseConfiguredValue.CURRENT):
                self._clear_mac_off_watch(name)
                return None
            if self.host != named_machines.local_machine():
                return None
            target = configuration.registered_target(name)
            if not isinstance(target, target_config.SshTarget) or target.platform != "macos":
                return None
            settings = eligibility.probe_settings(configuration.read(target.settings), registry)
            host = settings.host
            interval = settings.unreachable_backoff_s
        except (OSError, ValueError):
            return None
        watch = self.mac_off_watches.setdefault(name, MacOffWatch())
        active = watch.probe
        if active is not None:
            if not active.result.done():
                return None
            watch.probe = None
            answer = active.result.result()
            if not watch.probe_discarded and answer is not None and answer.host == host:
                previous = watch.reading
                returned = answer.answered and isinstance(previous, MacOffReading) and previous.host == host and not previous.answered
                watch.reading = replace(answer, pending_alert=returned)
        previous = watch.reading
        if isinstance(previous, MacOffReading) and previous.host != host:
            watch.reading = previous = NoMacOffReading()
            watch.delivery = None
        if isinstance(previous, MacOffReading) and previous.pending_alert:
            if watch.delivery is None:
                return previous
            if not watch.delivery.done():
                return None
            watch.reading = previous = replace(previous, pending_alert=False)
            watch.delivery = None
        if isinstance(previous, MacOffReading) and self.clock.now() < previous.finished_at + interval:
            return None
        controller = offload.ProcessController(launch_gate=self.capture_launch_gate)
        result: Future[MacOffReading | None] = Future()
        thread = threading.Thread(target=self._read_mac_off_probe, args=(settings, name, controller, result),
                                  name=f"{name}-off-probe", daemon=True)
        watch.probe_discarded = False
        try:
            thread.start()
        except RuntimeError as error:
            print(f"memory admission: cannot start the probe of {name}: {error}", file=sys.stderr)
        else:
            watch.probe = MacOffProbe(controller, thread, result)
        return None

    def _read_mac_off_probe(self, settings: eligibility.SshProbeSettings, name: str, controller: offload.ProcessController,
                            result: Future[MacOffReading | None]) -> None:
        from scripts.mac_test import offload

        try:
            with controller.own_captures():
                probe = offload.probe_mac_host(controller, settings, name, (), record_result=False)
        except command_capture.CaptureStopped:
            result.set_result(None)
        except Exception as error:
            print(f"memory admission: cannot probe {name}: {error}", file=sys.stderr)
            result.set_result(None)
        else:
            result.set_result(MacOffReading(settings.host, self.clock.now(), isinstance(probe, offload.MacHostProbeSnapshot)))

    def _send_mac_return_alert(self, name: str, reading: MacOffReading) -> bool:
        if not switch.allowed(MAC_RETURN_ALERT) or not target_config.live_machine_switched_off(name):
            return False
        recipient = duty_alert.recipient(staff.Duty.MACHINE_OUTAGE_ALERTS)
        if recipient.missing_duty is not None:
            return False
        shown = "Mac" if name == target_config.MAC_TARGET else name
        return self.mac_return_alert_send.send(recipient.address,
            MAC_RETURN_TITLE + f"\nAsk nate if the {shown} switch goes on.",
            once_key=f"mac-answers-while-off:{name}:{reading.finished_at}")

    def _mark_mac_berth_return(self, reason: str) -> None:
        """Require a new install after an off switch or a transport failure."""
        with self.mac_recovery_lock:
            previous = self.mac_berth_return
            if previous is not None and previous.reason == reason:
                return
            self._hold_mac_berth(reason)
            self.mac_berth_stopped_inputs = None

    def _hold_mac_berth(self, reason: str) -> None:
        """Save the reason. The start time and the sent alert stay until an install ends the hold."""
        previous = self.mac_berth_return
        self._save_mac_install_hold(replace(previous, reason=reason) if previous is not None
                                    else MacInstallHold(reason, self.clock.now()))

    def _save_mac_install_hold(self, hold: MacInstallHold) -> None:
        self.mac_berth_return = hold
        try:
            self.writes.require(self.mac_berth_pending_file)
            write_text_atomic(self.mac_berth_pending_file, hold.file_text(), new_file_mode=0o600)
        except (OSError, override_guard.SharedStateWriteRefused) as error:
            print(f"memory admission: cannot save the Mac install hold: {error}", file=sys.stderr)

    def _read_mac_install_hold(self) -> MacInstallHold | None:
        try:
            saved = read_mac_install_hold(self.mac_berth_pending_file)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as error:
            return MacInstallHold(f"{MAC_BERTH_INSTALL_FAILED}: {error}", self.clock.now())
        return saved if saved.failed else replace(saved, reason=MAC_BERTH_INSTALL_PENDING)

    def _fail_mac_berth_install(self, detail: str) -> None:
        self._hold_mac_berth(f"{MAC_BERTH_INSTALL_FAILED}: {' '.join(detail.split())}")

    def _start_mac_berth_install(self, _settings: eligibility.SshProbeSettings, *, claude_head: str) -> None:
        """Start the install after a probe confirms the Mac can answer."""
        from scripts.mac_test import offload

        with self.mac_recovery_lock:
            pending = self.mac_berth_return
            if pending is None or self.mac_berth_install is not None or self.closed:
                return
            inputs = _mac_berth_inputs(claude_head)
            if self.mac_berth_stopped_inputs == inputs:
                return
            self.mac_berth_stopped_inputs = None
            if not target_config.target_enabled(conf.read("build_targets"), "mac"):
                return
            controller = offload.ProcessController(launch_gate=self.capture_launch_gate)
            thread = threading.Thread(target=self._install_mac_berth, args=(controller, inputs),
                                      name="mac-berth-install", daemon=True)
            try:
                thread.start()
            except RuntimeError as error:
                self._fail_mac_berth_install(str(error))
            else:
                self.mac_berth_install = MacBerthInstall(controller, thread)
                if pending.reason != MAC_BERTH_INSTALL_PENDING:
                    self._hold_mac_berth(MAC_BERTH_INSTALL_PENDING)

    def _install_mac_berth(self, controller: offload.ProcessController, inputs: MacBerthInputs) -> None:
        from scripts.mac_test import offload

        try:
            with controller.own_captures():
                failure = offload.refresh_cargo_berth(controller, self.socket_path)
        except command_capture.CaptureStopped:
            failure = "the install stopped"
        except Exception as error:
            failure = str(error) or type(error).__name__
        with self.mac_recovery_lock:
            self.mac_berth_install = None
            hold = self.mac_berth_return
            # A lost connection or an off switch during the install changes the reason, so the Mac needs a new install.
            if self.closed or hold is None or hold.reason != MAC_BERTH_INSTALL_PENDING:
                return
            if not failure:
                try:
                    self.mac_berth_pending_file.unlink(missing_ok=True)
                except OSError as error:
                    failure = str(error)
            if failure:
                self._fail_mac_berth_install(failure)
                # A queue refusal ends when the placement can open, so the next probe tries again.
                # Any other failure repeats until something changes, so it alerts once and waits for a change.
                refused = "mac cargo gate refused:" in failure or "Refused:" in failure
                self.mac_berth_stopped_inputs = None if refused else inputs
            else:
                self.mac_berth_return = None
                if (worker := self.host_targets.get(("mac", "mac"))) is not None:
                    worker.expedite_all()
                return
            stopped = self.mac_berth_stopped_inputs is not None
        if stopped and switch.allowed(PLACEMENT_ALERT):
            detail = " ".join(failure.split())
            sent = self.settlement_alert_send.send_build_queue_alert(
                f"Build queue: the cargo-berth install failed on the Mac, so Mac work waits.\nFailure: {detail}\n"
                + "The next install starts after a new cargo-liner main commit, a new ~/.claude commit on the Mac,"
                + " a Mac return or a queue service reload.",
                once_key=f"mac-berth-install-failed:{int(hold.since)}:{detail}")
            if sent:
                self._confirm_mac_berth_alert(hold)

    def _confirm_mac_berth_alert(self, alerted: MacInstallHold) -> None:
        """Save that the install alert of this hold was sent. The idle Mac watches are then silent."""
        with self.mac_recovery_lock:
            hold = self.mac_berth_return
            if not self.closed and hold is not None and hold.since == alerted.since:
                self._save_mac_install_hold(replace(hold, alert_sent=True))

    def _request_mac_disk_recovery(self, host: str, request: MacDiskRecoveryRequest, *,
                                   floor: float | None = None) -> MacDiskRecoveryState:
        """Read the recovery state and start a sweep if requested."""
        from scripts.build_targets.build_targets import MacDiskRecoveryActive, MacDiskRecoveryInactive, MacDiskSweep
        from scripts.mac_test import offload

        def recover(sweep: Callable[[], None], disk: offload.MacDiskShort,
                    controller: offload.ProcessController) -> None:
            try:
                with controller.own_captures():
                    sweep()
            except command_capture.CaptureStopped:
                pass
            except (OSError, ValueError) as error:
                print(f"memory admission: Mac disk recovery failed: {error}", file=sys.stderr)
            finally:
                with self.mac_recovery_lock:
                    del self.mac_disk_recoveries[host]
                    # A probe must start after the sweep ends to clear the shortage.
                    self.mac_disk_shortages[host] = MacDiskShortage(disk, time.monotonic_ns())
                    # The immediate probe can still report low disk space.
                    self.mac_disk_retry_at[host] = self.clock.monotonic() + self._waiting_pass_interval()
                    for (provider, _), worker in self.host_targets.items():
                        if provider == "mac":
                            worker.expedite_all()

        with self.mac_recovery_lock:
            active = self.mac_disk_recoveries.get(host)
            if active is not None:
                disk = request.disk if isinstance(request, MacDiskSweep) else active.disk
                return MacDiskRecoveryActive(disk)
            if not isinstance(request, MacDiskSweep):
                shortage = self.mac_disk_shortages.get(host)
                if shortage is not None and self._mac_disk_excluded(host, floor):
                    return MacDiskRecoveryActive(shortage.disk)
                return MacDiskRecoveryInactive()
            if self.closed or self.clock.monotonic() < self.mac_disk_retry_at.get(host, 0):
                return MacDiskRecoveryInactive()
            self.mac_disk_shortages[host] = MacDiskShortage(request.disk, time.monotonic_ns())
            controller = offload.ProcessController(floor_lock_mode=command_capture.FloorLockMode.RETURN_SHORT,
                                                   launch_gate=self.capture_launch_gate)
            thread = threading.Thread(target=recover, args=(request.run, request.disk, controller),
                                      name="mac-disk-recovery", daemon=True)
            self.mac_disk_recoveries[host] = MacDiskRecovery(request.disk, controller, thread)
            try:
                thread.start()
            except RuntimeError:
                del self.mac_disk_recoveries[host]
                raise
            return MacDiskRecoveryActive(request.disk)

    def _mac_step_policies(self, target: target_config.LocalTarget | target_config.SshTarget,
                           configuration: conf.ConfigRead, cycle: _MacHostProbeCycle,
                           ) -> dict[placement.HostEvidenceKey, _MacStepPolicy]:
        """Read the policy for each step in this cycle."""
        from scripts.build_targets import build_targets
        from scripts.mac_test import eligibility

        policies: dict[placement.HostEvidenceKey, _MacStepPolicy] = {}
        name = target.name if isinstance(target, target_config.SshTarget) else "mac"
        for key in cycle.keys:
            sent = key.command_kind
            kind = eligibility.recorded_step_kind(key.step) if isinstance(sent, placement.CommandKindNotSent) else sent
            if kind in placement.STEP_COMMAND_KINDS:
                try:
                    for step in eligibility.remote_step_kinds(kind):
                        result = eligibility.mac_step_eligibility(configuration, Path(key.repository), key.package,
                            build_targets.remote_verb(cast(placement.StepCommandKind, step)), name,
                            kind=step, backoff=eligibility.NO_BACKOFF, switch_check=key.mac_switch_check,
                            mac_repository=self.repository_identities.mac_identity(key.repository))
                        if isinstance(result, eligibility.IneligibleMacStep):
                            policies[key] = target_config.ExcludedTarget(target, result.reason)
                            break
                        policies[key] = result
                except (OSError, UnicodeError, ValueError) as error:
                    policies[key] = placement.HostEvidenceUnavailable(key, cycle.observed_at, str(error))
        return policies

    def _read_mac_host(self, target: target_config.LocalTarget | target_config.SshTarget,
                       configuration: conf.ConfigRead, cycle: _MacHostProbeCycle) -> _MacHostReading:
        """Read the Mac once and refresh the local claims after SSH."""
        from scripts.mac_test import claim_state, eligibility, offload
        from scripts.mac_test.mirror_root import MacMirrorRoot

        name = target.name
        settings = eligibility.probe_settings(configuration)
        policies = self._mac_step_policies(target, configuration, cycle)
        paths = claim_state.state_paths(name)
        with claim_state.locked(paths.lock, wait=False):
            before_probe = claim_state.read_claims(paths)
        probed_claims: dict[Path, tuple[HeldClaim, offload.MacClaimProbe]] = {}
        for claim in before_probe:
            record = claim.record
            if "remote_host" not in record or record["remote_host"] != settings.host:
                continue
            mirror = claim_state.saved_mac_repository(record)
            if isinstance(mirror, claim_state.MacMirrorIdentity):
                folder = offload.fixed_folder_record(claim_state.claim_identity(record), name, mirror.fence_scope_key())
                saved_origin = record.get("mac_watch_origin")
                origin = (offload.SavedMacProbeOrigin(MacMirrorRoot(saved_origin["mirror_root"]), saved_origin["machine_id"])
                          if saved_origin is not None else offload.LegacyMacProbeOrigin())
                probed_claims[claim.path] = (claim, offload.MacClaimProbe(mirror.mirror_name, folder, origin))
        scans = sorted((scan for _, scan in probed_claims.values()), key=lambda scan: (scan.mirror, scan.folder.path))
        probe_started = time.monotonic_ns()
        recovering_run = any(key.mac_switch_check is target_config.MacSwitchCheck.AT_LAUNCH_PERMISSION
                             for key in cycle.keys)
        probe = self._probe_mac_host(name, settings, scans, recovering_run=recovering_run)
        with claim_state.locked(paths.lock, wait=False):
            claims, _ = claim_state.sweep_mac_replacements(paths, claim_state.read_claims(paths))
        if isinstance(probe, offload.MacHostProbeSnapshot):
            with self.mac_recovery_lock:
                shortage = self.mac_disk_shortages.get(settings.host)
                if (shortage is not None and probe_started >= shortage.since
                        and (isinstance(shortage.reading, NoMacDiskReading)
                             or probe_started >= shortage.reading.probe_started)
                        and settings.host not in self.mac_disk_recoveries):
                    reading = MacDiskReading(probe_started, probe.disk.free_gib)
                    self.mac_disk_shortages[settings.host] = replace(shortage, reading=reading)
        return _MacHostReading(cycle.observed_at, settings, policies, claims, probed_claims, probe)

    def _probe_mac_host(self, name: str, settings: eligibility.SshProbeSettings, claims: list[offload.MacClaimProbe], *,
                        recovering_run: bool) -> offload.MacHostProbeSnapshot | _MacHostExcluded:
        """Run one shared command when the host permits a probe."""
        from scripts.mac_test import eligibility, offload

        configuration = settings.configuration
        outage = self.mac_outages.get(name)
        awaiting_answer = outage is not None and not outage.recovery_observed
        enabled = target_config.target_enabled(_provider_configuration().read("build_targets"), name)
        if name == "mac" and not enabled:
            self._mark_mac_berth_return("off")
        if name == "mac" and enabled and outage is not None and awaiting_answer:
            if self.mac_berth_outage_at != outage.reported_at:
                self._mark_mac_berth_return("unreachable")
                self.mac_berth_outage_at = outage.reported_at
        if not enabled and not claims and not awaiting_answer and not recovering_run:
            return _MacHostExcluded("off")
        recover = self._begin_mac_backoff_probe(name)
        try:
            if self.closing.is_set():
                raise command_capture.CaptureStopped
            if not recover and isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff):
                if name == "mac" and enabled:
                    self._mark_mac_berth_return("backoff")
                return _MacHostExcluded("backoff")
            if name == "mac" and enabled and isinstance(
                    eligibility.read_failed_probe(eligibility.state_directory(name), time.time()), eligibility.FailedProbe):
                self._mark_mac_berth_return("unreachable")
            controller = offload.ProcessController(launch_gate=self.capture_launch_gate)
            if name == "mac" and not enabled:
                probe = offload.probe_mac_host(controller, settings, name, claims, record_result=False)
                return _MacHostExcluded("unreachable") if isinstance(probe, offload.UnavailableProbe) else probe
            probe = offload.probe_mac_host(controller, settings, name, claims)
            if name == "mac" and enabled and isinstance(probe, offload.UnavailableProbe):
                self._mark_mac_berth_return("unreachable")
            if isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff):
                return _MacHostExcluded("backoff")
            if isinstance(probe, offload.UnavailableProbe):
                self._write_probe_backoff(name, configuration, retry=not recover)
                return _MacHostExcluded("unreachable")
            if name == "mac" and enabled:
                self._start_mac_berth_install(settings, claude_head=probe.claude_head)
            return probe
        finally:
            if recover:
                with self.mac_recovery_lock:
                    self.mac_recovery_retry_at[name] = self.clock.monotonic() + self._waiting_pass_interval()

    def _write_probe_backoff(self, target: str, configuration: conf.ConfigRead, *, retry: bool = True) -> None:
        """Retry the probe record lock until the service stops."""
        from scripts.mac_test import offload

        until = time.time() + configuration.number("unreachable_backoff_s")
        while not self.closing.is_set():
            try:
                offload.write_backoff(until, target, wait=False, strict=True)
            except BlockingIOError:
                interval = self._waiting_pass_interval()
                if not retry or not interval or self.closing.wait(interval):
                    return
            except OSError:
                return
            else:
                return

    def _mac_step_eligibility(self, target: target_config.LocalTarget | target_config.SshTarget,
                              key: placement.HostEvidenceKey,
                              repository: eligibility.KnownRepository | target_config.ExcludedTarget,
                              reading: _MacHostReading
                              ) -> target_config.EligibleTarget | target_config.ExcludedTarget:
        """Apply the step and session rules to the shared Mac reading."""
        from scripts.build_targets import build_targets
        from scripts.mac_test import claim_state, eligibility, mac_test, offload

        if isinstance(repository, target_config.ExcludedTarget):
            return repository
        name = key.destination.target
        paths = claim_state.state_paths(name)
        settings = target.settings if isinstance(target, target_config.SshTarget) else eligibility.DEFAULT_MAC_SETTINGS
        capacity = mac_test.free_now(paths, settings, Path(key.repository), session=key.session,
                                    lineage=self.owner_lineage(key.local_hold_owner), configuration=reading.settings.configuration,
                                    mac_scope=key.destination.scope, recover_mac_backoff=True,
                                    switch_check=key.mac_switch_check)
        if capacity == "blocked":
            return target_config.ExcludedTarget(target, capacity)
        if isinstance(reading.probe, _MacHostExcluded):
            return target_config.ExcludedTarget(target, reading.probe.reason)
        answer = build_targets.mac_disk_recovery_eligibility(
            target, reading.settings, repository, reading.probe.disk,
            partial(self._request_mac_disk_recovery, floor=offload.mac_disk_floor(reading.settings)))
        if isinstance(answer, target_config.EligibleTarget) and capacity in ("busy", "state"):
            return target_config.ExcludedTarget(target, capacity)
        return answer

    def _mac_claim_execution(self, reading: _MacHostReading, claim: HeldClaim, record: RemoteJobClaim
                             ) -> execution_identity.ExecutionEvidence:
        """Read the scan result for the exact claim."""
        from scripts.mac_test import offload

        scanned = reading.probed_claims.get(claim.path)
        if scanned is not None and claim == scanned[0] and not isinstance(reading.probe, _MacHostExcluded):
            result = reading.probe.claims.get(scanned[1])
            if isinstance(result, offload.MacMirrorProcess):
                return execution_identity.ObservedExecution(execution_identity.ProcessExecution(
                    record["remote_host"], record.get("instance_generation", ""), result.pid, result.start_time))
            if isinstance(result, offload.MacClaimIdle) and record.get("cleanup_pending"):
                return execution_identity.ExecutionNotStarted()
        return execution_identity.ExecutionEvidenceUnavailable("remote execution remains unresolved", reading.observed_at)

    def owner_lineage(self, owner: placement.SubmittingOwner | placement.NoLocalHoldOwner) -> process_lineage.CallerLineage:
        """Only the submitting process can use a kept run."""
        from scripts.build_targets import build_targets

        if isinstance(owner, placement.SubmittingOwner) and owner.host == self.host:
            return build_targets.read_caller_lineage(self.proc.path, owner.pid, owner.start_time)
        return process_lineage.UnavailableCallerLineage("the caller identity is unavailable")

    def _target_hold(
        self, destination: placement.PlacementDestination, session: placement.SubmittingSession,
        owner: placement.SubmittingOwner | placement.NoLocalHoldOwner,
    ) -> tuple[placement.AllowedHost | placement.TemporaryExclusion, placement.ResourceHolder]:
        """Apply the same holder and keep rules to each configured machine."""
        from scripts.build_hold import build_hold
        from scripts.build_hold.shared_state_defaults import ssh_hold_target
        from scripts.build_targets import build_targets

        local = destination.provider == "local"
        with ssh_hold_target("" if local else destination.target):
            directory = build_hold.holder_directory()
            holds = build_hold.home_holds(directory)
            unknown = placement.ResourceHolderUnknown()
            if not local and not holds.in_force:
                return placement.AllowedHost(), unknown
            lineage = self.owner_lineage(owner)
            blocking = build_targets.hold_waited_on(holds, session, directory, lineage)
            if isinstance(blocking, build_targets.NoBlockingHold):
                return placement.AllowedHost(), unknown
        holder: placement.ResourceHolder
        try:
            _ = uuid.UUID(blocking.key)
        except ValueError:
            holder = placement.ResourceHolderUnit(blocking.name)
        else:
            holder = placement.ResourceHolderSession(blocking.key)
        return placement.TemporaryExclusion("blocked" if local else placement.TARGET_HELD), holder

    def _remote_target_hold(
        self, destination: placement.PlacementDestination, session: placement.SubmittingSession,
        owner: placement.SubmittingOwner,
    ) -> tuple[placement.AllowedHost | placement.TemporaryExclusion | placement.EvidenceNeeded, placement.ResourceHolder]:
        if destination.provider not in ("mac", "ssh"):
            return placement.AllowedHost(), placement.ResourceHolderUnknown()
        try:
            hold, holder = self._target_hold(destination, session, owner)
            if (isinstance(hold, placement.AllowedHost)
                    and (destination.provider == "mac" or is_mac_linux_guest(destination))):
                from scripts.mac_test import claim_state, mac_test

                paths = mac_test.state_paths() if is_mac_linux_guest(destination) or destination.target == "mac" else mac_test.state_paths(destination.target)
                try:
                    block = mac_test.blocking_claim_block(paths, session, self.owner_lineage(owner))
                except claim_state.StateReadError as error:
                    # An unreadable block closes this host only. The run can use another host.
                    return placement.TemporaryExclusion(
                        f"The guest block file is unreadable. {error}" if destination.provider == "ssh" else "state"), holder
                if not isinstance(block, mac_test.NoMacBlock):
                    return placement.TemporaryExclusion("blocked"), holder
            return hold, holder
        except (OSError, ValueError) as error:
            return (placement.EvidenceNeeded(f"{destination.target} hold state is unreadable: {error}"),
                    placement.ResourceHolderUnknown())

    def _read_target_evidence(self, key: placement.HostEvidenceKey) -> placement.HostEvidence:
        """Read local hold policy or remote provider claims."""
        from scripts.build_targets import build_targets
        from scripts.mac_test import claim_state, mac_test, offload
        from scripts.mac_test.eligibility import recorded_step_kind
        from scripts.production.gate_routes import SuiteMode

        destination = key.destination
        if destination.provider == "local":
            local_eligibility, local_holder = self._target_hold(destination, key.session, key.local_hold_owner)
            return placement.FreshHostEvidence(key, self.clock.now(), "", local_eligibility, holder=local_holder)
        if destination.provider == "scaler":
            from scripts.build_targets.gate_targets import configured_scaler_gate

            try:
                candidate = configured_scaler_gate(conf.read("build_targets"), destination.target)
                eligibility = (candidate.eligibility if (destination, key.settings) == (candidate.destination, candidate.settings)
                               else placement.FixedExclusion("The scaler differs from the configured target"))
            except conf.Unusable as error:
                eligibility = placement.FixedExclusion(str(error))
            observed_at = self.clock.now()
            if isinstance(eligibility, placement.AllowedHost):
                mode = SuiteMode.TARGETED if key.step == SuiteMode.TARGETED.value else SuiteMode.GATE
                reading = self._scaler_reading(destination.target, mode, command_daily_limit(key.command), key.aws_only)
                eligibility, observed_at = reading.eligibility, reading.started_at
            return placement.FreshHostEvidence(key, observed_at, key.configuration_generation, eligibility)
        if is_mac_linux_guest(destination):
            return self._read_mac_linux_guest(key)
        request = self.host_requests.get(key)
        if request is None:
            return placement.HostEvidenceUnavailable(key, self.clock.now(), "the placement request is unavailable")
        if destination.provider not in ("mac", "ssh"):
            return placement.HostEvidenceUnavailable(key, self.clock.now(), "provider uses its existing admission path")
        target = records.effective_target(destination.target, key.settings)
        if isinstance(target, records.UnregisteredTarget):
            return placement.HostEvidenceUnavailable(key, self.clock.now(), "target is no longer configured")
        configuration = conf.read(target.settings if isinstance(target, target_config.SshTarget) else "mac_test",
                                  load=conf.read_bytes)
        if isinstance(target, target_config.SshTarget):
            transport = target_config.read_execution_transport(target, configuration=configuration)
            if isinstance(transport, BoxTransport):
                from scripts.aws_target.hana_placement_adapter import read_gpu_evidence

                return read_gpu_evidence(transport, key, request, configuration=configuration)
        cycle = _MAC_HOST_PROBE_CYCLE.get()
        shared: _MacHostReading | _ReadProviderPerKey = _ReadProviderPerKey()
        if destination.provider == "mac" and isinstance(cycle, _MacHostProbeCycle):
            if isinstance(cycle.reading, _MacHostNotRead):
                try:
                    cycle.reading = self._read_mac_host(target, configuration, cycle)
                except (OSError, UnicodeError, ValueError) as error:
                    cycle.reading = _MacHostUnreadable(cycle.observed_at, str(error))
            if isinstance(cycle.reading, _MacHostUnreadable):
                return placement.HostEvidenceUnavailable(key, cycle.reading.observed_at, cycle.reading.reason)
            shared = cycle.reading
        sent = key.command_kind
        kind = recorded_step_kind(key.step) if isinstance(sent, placement.CommandKindNotSent) else sent
        eligibility: placement.HostEligibility
        observed_at = shared.observed_at if isinstance(shared, _MacHostReading) else self.clock.now()
        disk_recovery: build_targets.MacDiskRecoveryPending | build_targets.MacDiskRecoveryInactive
        disk_recovery = build_targets.MacDiskRecoveryInactive()
        if build_targets.mac_run_bypasses_repository_policy(target, kind):
            eligibility = placement.AllowedHost()
        elif kind not in placement.STEP_COMMAND_KINDS:
            # The target can never run this command, so a pinned step refuses at once.
            return placement.FreshHostEvidence(key, observed_at, "", placement.FixedExclusion("command"))
        else:
            if isinstance(shared, _MacHostReading):
                policy = shared.policies[key]
                if isinstance(policy, placement.HostEvidenceUnavailable):
                    return policy
                answer = self._mac_step_eligibility(target, key, policy, shared)
            elif isinstance(target, target_config.SshTarget):
                recover = target.platform == "macos" and self._begin_mac_backoff_probe(target.name)
                try:
                    answer = build_targets.ssh_target_eligibility(target, Path(request.constraints.repository),
                        request.constraints.package, kind, target_config.ANY_ELIGIBLE_TARGET, new_step=True,
                        session=key.session, lineage=self.owner_lineage(key.local_hold_owner),
                        configuration=configuration, mac_scope=destination.scope,
                        recover_mac_backoff=recover, request_disk_recovery=self._request_mac_disk_recovery)
                finally:
                    if recover:
                        with self.mac_recovery_lock:
                            self.mac_recovery_retry_at[target.name] = self.clock.monotonic() + self._waiting_pass_interval()
            else:
                answer = build_targets.mac_target_eligibility(target, Path(request.constraints.repository),
                    request.constraints.package, kind, target_config.ANY_ELIGIBLE_TARGET, session=key.session,
                    lineage=self.owner_lineage(key.local_hold_owner), configuration=configuration, mac_scope=destination.scope,
                    request_disk_recovery=self._request_mac_disk_recovery)
            if isinstance(answer, build_targets.MacDiskRecoveryPending):
                disk_recovery = answer
            eligibility = (placement.TemporaryExclusion(answer.reason)
                if isinstance(answer, target_config.ExcludedTarget) else placement.AllowedHost())
            if destination.provider == "mac" and isinstance(eligibility, placement.AllowedHost):
                eligibility = (shared.mirror_root_eligibility if isinstance(shared, _MacHostReading)
                               else _read_mac_mirror_root_eligibility())
        paths = claim_state.state_paths(destination.target)
        if isinstance(shared, _MacHostReading):
            held = shared.claims
        else:
            with claim_state.locked(paths.lock):
                held, _ = claim_state.sweep_mac_replacements(paths, claim_state.read_claims(paths))
        # Routing keeps a busy or blocked Mac eligible so a step can wait for it. Placement must
        # wait too, or each pass makes a new attempt that the Mac refuses. A Mac run skips the
        # repository policy, so this check is the only one that sees a block from another session.
        # An unreadable block or claim record also waits: it can hide a block.
        if (isinstance(eligibility, placement.AllowedHost)
                and (isinstance(shared, _ReadProviderPerKey) or build_targets.mac_run_bypasses_repository_policy(target, kind))
                and isinstance(target, target_config.SshTarget)
                and target.platform == "macos"):
            mac_answer = mac_test.free_now(paths, target.settings, Path(request.constraints.repository),
                                           session=key.session, lineage=self.owner_lineage(key.local_hold_owner), configuration=configuration,
                                           mac_scope=destination.scope, switch_check=key.mac_switch_check)
            if mac_answer in ("blocked", "busy", "state"):
                eligibility = placement.TemporaryExclusion(mac_answer)
        if destination.provider == "mac" and isinstance(eligibility, placement.AllowedHost):
            with self.mac_recovery_lock:
                if reason := self._mac_berth_hold(destination, key.mac_switch_check, installer=key.mac_berth_installer):
                    eligibility = placement.TemporaryExclusion(reason)
        if paths.platform == "macos":
            held = tuple(claim for claim in held if mac_test.claim_uses_mac_lane(claim, mac_test.MacClaimKind.MIRROR))
        adopted: list[placement.AdoptedProviderClaim] = []
        cleanup: list[placement.RetainedCleanupClaim] = []
        executions: list[tuple[placement.ProviderClaimReference, execution_identity.ExecutionEvidence]] = []
        holder = placement.ResourceHolderUnknown()
        diagnostic: placement.BusyProviderDiagnostic | placement.NoProviderDiagnostic = placement.NO_PROVIDER_DIAGNOSTIC
        scope = destination.scope
        if paths.platform == "linux":
            scope = claim_state.target_claim_scope(paths, request.constraints.repository)
        mirror_name = scope.name if isinstance(scope, claim_state.RepositoryScope) else ""
        for claim in held:
            if paths.platform == "macos":
                lane_status = mac_test.claim_lane_status(paths, claim, scope, mirror_name=mirror_name)
                if lane_status is mac_test.LaneClaimStatus.NO_LIVE_CLAIM:
                    continue
                if isinstance(eligibility, placement.AllowedHost) and lane_status is mac_test.LaneClaimStatus.HELD:
                    eligibility = placement.TemporaryExclusion("busy")
                if mac_test.run_is_kept(claim.record) or claim.record.get("cleanup_pending"):
                    # A kept claim names the busy cause only when it holds the lane; the next run takes over
                    # a recoverable one, so it does not keep the Mac busy (L3116, the cargo-liner install).
                    if (isinstance(diagnostic, placement.NoProviderDiagnostic)
                            and lane_status is mac_test.LaneClaimStatus.HELD):
                        diagnostic = placement.BusyProviderDiagnostic(
                            destination.target, claim.record["what"] + " (kept for cleanup)", claim.record["since"])
                    continue
            elif not (mac_test.claim_blocks_scope(paths, claim, scope) and mac_test.run_holds_work(claim.record)):
                continue
            diagnostic = placement.BusyProviderDiagnostic(destination.target, claim.record["what"], claim.record["since"])
            session_id = claim.record.get("holder_session", "")
            if session_id and session_id != claim_state.session_id(key.session):
                holder = placement.ResourceHolderSession(session_id)
                break
        generation = ""
        for claim in held:
            record = claim.record
            if "remote_host" not in record or "replaced_reservation" in record:
                continue
            reference_scope = claim.scope
            if paths.platform == "macos":
                saved = self.assignments.get(execution_identity.attempt_key(record["episode"], record["attempt"]))
                if saved is not None:
                    assigned = saved.assignment.destination
                    if (assigned.provider == destination.provider and assigned.target == destination.target
                            and claim.matches_mac_assignment_scope(assigned.scope)):
                        reference_scope = assigned.scope
            reference = placement.ProviderClaimReference(destination.provider, destination.target, reference_scope,
                record["claim_id"], record["episode"], record["attempt"])
            session_id = record["submitting_session"]
            session = OwningSession(session_id) if session_id else NoOwningSession()
            if record.get("cleanup_pending", False):
                owner = (placement.CleanupOwner.ENDED if paths.platform == "macos" and claim_state.claim_owner_ended(record)
                         else placement.CleanupOwner.LIVE)
                cleanup.append(placement.RetainedCleanupClaim(reference, "provider cleanup remains unresolved", owner))
                execution = (self._mac_claim_execution(shared, claim, record) if isinstance(shared, _MacHostReading)
                    else execution_identity.ExecutionEvidenceUnavailable("provider cleanup remains unresolved", observed_at))
                executions.append((reference, execution))
                continue
            adopted.append(placement.AdoptedProviderClaim(reference,
                placement.ClaimHolderIdentity(self.host, record["pid"], record["proc_start"]),
                session, record["remote_host"], record.get("instance_generation", "")))
            execution = (self._mac_claim_execution(shared, claim, record) if isinstance(shared, _MacHostReading)
                         else self._observe_provider_execution(destination, record, configuration))
            executions.append((reference, execution))
        observed_at = shared.observed_at if isinstance(shared, _MacHostReading) else self.clock.now()
        evidence = (key, observed_at, generation, eligibility, tuple(adopted), tuple(cleanup),
                    tuple(executions), holder, diagnostic)
        probe_answered = isinstance(shared, _MacHostReading) and isinstance(shared.probe, offload.MacHostProbeSnapshot)
        if isinstance(disk_recovery, build_targets.MacDiskRecoveryPending):
            return MacDiskRecoveryPendingEvidence(*evidence, disk=disk_recovery.disk, probe_answered=probe_answered)
        return placement.FreshHostEvidence(*evidence, probe_answered=probe_answered)

    def _read_mac_linux_guest(self, key: placement.HostEvidenceKey) -> placement.HostEvidence:
        from scripts.build_targets import build_targets, mac_linux
        from scripts.mac_test import mac_test, offload

        started_at = self.clock.now()
        backoff = mac_linux_backoff(started_at, key=key)
        if isinstance(backoff, placement.TemporaryExclusion):
            return placement.FreshHostEvidence(key, started_at, "", backoff)
        block = mac_test.blocking_claim_block(
            mac_test.state_paths(), key.session, self.owner_lineage(key.local_hold_owner))
        if not isinstance(block, mac_test.NoMacBlock):
            return placement.FreshHostEvidence(key, started_at, "", placement.TemporaryExclusion("blocked"))
        declined = placement.TemporaryExclusion(MAC_LINUX_NO_ANSWER)
        try:
            if (placement.is_legacy_gate_guest_target(backoff.target.name)
                    and isinstance(key.settings, placement.ConfiguredProviderSettings)):
                settings = mac_linux.read_settings(backoff.registry)
            else:
                settings = build_targets.read_gate_guest_settings(backoff.target, backoff.registry)
        except (mac_linux.GuestUnavailable, OSError, ValueError) as error:
            return placement.HostEvidenceUnavailable(key, started_at, str(error))
        if settings.ssh_hops[1] != key.destination.host:
            return placement.FreshHostEvidence(key, started_at, "",
                placement.TemporaryExclusion("The configured SSH route names a different guest"))
        route = GuestProbeRoute(settings.ssh_hops, settings.guest_user)
        try:
            if self.closing.is_set():
                raise command_capture.CaptureStopped
            _ = mac_linux.read_guest_main(settings, wait_limit_seconds=mac_linux.GUEST_REF_TIMEOUT_SECONDS,
                                         runner=partial(offload.run_probe_ssh, errors="replace"), placement_probe=True)
        except mac_linux.GuestProbeBackoff:
            return placement.FreshHostEvidence(key, started_at, "", placement.TemporaryExclusion("mac_linux_backoff"))
        except (mac_linux.GuestConnectDeadlineBeforeLaunch, OSError, ValueError) as error:
            return placement.HostEvidenceUnavailable(key, started_at, str(error))
        except (mac_linux.GuestConnectionFailed, subprocess.TimeoutExpired):
            return MacLinuxProbeFailureEvidence(key, started_at, "", declined, route=route)
        except mac_linux.GuestUnavailable as error:
            # A failed command can still prove that the guest answered. SSH exit 255 is ambiguous.
            # Exit 127 for a missing SSH client also clears the guard and keeps the slot held.
            message = str(error)
            prefix = "guest main probe exited "
            status, separator, _ = message.removeprefix(prefix).partition(":")
            answered = (message == "the guest main probe returned an invalid commit ID"
                        or message.startswith(prefix) and separator == ":"
                        and status.isascii() and status.isdecimal() and 0 < int(status) < 255)
            return MacLinuxProbeEvidence(key, started_at, "", declined, route=route, probe_answered=answered)
        except subprocess.SubprocessError as error:
            return placement.HostEvidenceUnavailable(key, started_at, str(error))
        return MacLinuxProbeEvidence(key, started_at, "", placement.AllowedHost(), route=route, probe_answered=True)

    def _observe_provider_execution(self, destination: placement.PlacementDestination, record: RemoteJobClaim,
                                    config: conf.ConfigRead) -> execution_identity.ExecutionEvidence:
        """Read existing mirror process evidence without invoking provider cleanup."""
        from scripts.mac_test import eligibility, offload, claim_state

        if self.closing.is_set():
            raise command_capture.CaptureStopped
        if isinstance(eligibility.read_backoff(time.time(), destination.target), eligibility.ActiveBackoff):
            return execution_identity.ExecutionEvidenceUnavailable("provider retry backoff is active", self.clock.now())
        saved = claim_state.saved_mac_repository(record)
        if not isinstance(saved, claim_state.MacMirrorIdentity):
            return execution_identity.ExecutionEvidenceUnavailable("the claim has no saved Mac mirror", self.clock.now())
        repository = eligibility.KnownRepository(saved.mirror_name, saved.key)
        script = offload.mirror_selector_script(repository, destination.target) + r'''
placement_pids=$(select_leftovers) || exit 1
for placement_pid in $placement_pids; do
    placement_start=$(ps -p "$placement_pid" -o lstart=) || continue
    [ -n "$placement_start" ] || continue
    printf '%s\t%s\n' "$placement_pid" "$placement_start"
done
'''
        host = record["remote_host"]
        try:
            # A build target registry without a usable unreachable wait raises conf.Unusable, a ValueError.
            probe = eligibility.probe_settings(config, _provider_configuration().read("build_targets"))
            options = offload.ssh_options(probe)
            if self.closing.is_set():
                raise command_capture.CaptureStopped
            result = offload.run_probe_ssh(["ssh", *options, host, "sh -c " + shlex.quote(script)],
                                           probe.probe_timeout_s)
            if result.returncode == 0:
                for line in result.stdout.splitlines():
                    pid, separator, start = line.partition("\t")
                    if separator and pid.isdecimal() and int(pid) > 0 and start.strip():
                        return execution_identity.ObservedExecution(execution_identity.ProcessExecution(
                            host, record.get("instance_generation", ""), int(pid), start.strip()))
                return execution_identity.ExecutionEvidenceUnavailable("remote execution remains unresolved", self.clock.now())
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        self._write_probe_backoff(destination.target, config)
        return execution_identity.ExecutionEvidenceUnavailable("remote execution remains unresolved", self.clock.now())

    def _remove_unheld_aws_gate_files(self) -> None:
        """Remove the AWS gate files of each claim no saved assignment holds (List 2718).

        Every atomic write in the state folder reads the whole folder, so each file left there slows each pass.
        """
        from scripts.aws_target import gate_dispatch

        held = {placement.assigned_claim_reference(saved.assignment).claim_id for saved in self.assignments.values()
                if saved.assignment.destination.provider == "scaler"}
        try:
            removed = gate_dispatch.remove_unheld_files(self.state_dir, held)
        except OSError as error:
            print(f"memory admission: AWS gate file removal failed: {error}", file=sys.stderr, flush=True)
            return
        if removed:
            print(f"memory admission: removed the AWS gate files of {removed} claims with no saved assignment",
                  file=sys.stderr, flush=True)

    def _prune_ended_placements(self, cutoff: float) -> None:
        """Remove the request and closed attempts of an episode whose owner ended before the cutoff."""
        last: dict[str, float] = {episode: request.since for episode, request in self.placement_requests.items()}
        active_remote: set[str] = set()
        for saved in self.assignments.values():
            episode = saved.assignment.episode
            report = saved.terminal_report
            at = report.received_at if isinstance(report, placement.TerminalAttemptReport) else saved.assignment.since
            last[episode] = max(last.get(episode, at), at)
            if _holds_consumed_guest_slot(saved) or _holds_scaler_slot(saved):
                active_remote.add(episode)
        owners = {saved.assignment.episode: saved.assignment.owner for saved in self.assignments.values()}
        owners.update((episode, request.owner) for episode, request in self.placement_requests.items())
        ended = {episode for episode, at in last.items()
                 if at < cutoff and episode not in self.current_assignments and episode not in active_remote
                 and not self._placement_owner_live(owners[episode])}
        if not ended:
            return
        self.input_event_count += 1
        ended_scaler = False
        for saved in self.assignments.values():
            if saved.assignment.episode not in ended:
                continue
            self._end_remote_trace(saved, abandoned=True)
            if saved.assignment.destination.provider == "scaler":
                ended_scaler = True
            # A lint step whose owner ended with no report can leave its unit; the queue removes it (List 2681).
            elif (isinstance(saved.terminal_report, placement.NoTerminalReport)
                    and (unit := self._lint_step_unit(saved.assignment)) is not None):
                step_unit.remove(unit.name)
        self.assignments = {key: saved for key, saved in self.assignments.items()
                            if saved.assignment.episode not in ended}
        if ended_scaler:
            self._remove_unheld_aws_gate_files()
        for episode in ended:
            if (request := self.placement_requests.get(episode)) is not None:
                self._end_placement_rank(request)
            _ = self.placement_requests.pop(episode, None)
            _ = self.placement_request_digests.pop(episode, None)
            _ = self.pinned_episodes.pop(episode, None)
            _ = self.placement_received_at.pop(episode, None)
            _ = self.placement_heard_at.pop(episode, None)
            _ = self.prerequisites.pop(episode, None)
            _ = self.placement_eligibility.pop(episode, None)
            self._remove_waiter(self.waiters.get(episode))

    def _placement_owner_live(self, owner: placement.SubmittingOwner) -> bool:
        return owner.host == self.host and self._live(wire.Owner(owner.pid, owner.start_time))

    def _saved_assignment(self, episode: str, attempt: str
                          ) -> records.SavedPlacementAssignment | status_wire.UnknownPlacementStatus:
        return self.assignments.get(execution_identity.attempt_key(episode, attempt),
            status_wire.UnknownPlacementStatus(episode, attempt))

    def _awaits_mac_report(self, saved: records.SavedPlacementAssignment, *,
                           settlement: DispatchEvidence | None = None) -> bool:
        """Keep consumed Mac attempts open while their coordinator can report."""
        assignment = saved.assignment
        report = saved.terminal_report
        # SettlementRequest, AttemptCompleted, and AttemptLost are reports from the coordinator.
        if isinstance(report, placement.TerminalAttemptReport):
            if report.outcome != GUEST_SETTLEMENT_REQUESTED:
                return False
            # An inferred request needs proof of no start before a retry.
            if settlement is not None and (saved.guest_settlement_requested_by_coordinator
                                           or isinstance(settlement.result, GuestNoStartSettled)):
                return False
        return (isinstance(saved.permission, placement.PermissionConsumed)
                and (assignment.destination.provider == "mac" or is_mac_linux_guest(assignment.destination))
                and self.current_assignments.get(assignment.episode) == execution_identity.attempt_key(
                    assignment.episode, assignment.attempt)
                and self._placement_owner_live(assignment.owner))

    def _provider_release_evidence(self, saved: records.SavedPlacementAssignment, keys: PlacementEvidenceKeys | None = None
                                   ) -> placement.HostEvidence | placement.EvidenceNeeded | NoSubmittedPlacementRequest:
        """Read evidence for the submitted request under the current configuration."""
        submitted = self.placement_requests.get(saved.assignment.episode, NoSubmittedPlacementRequest())
        if isinstance(submitted, NoSubmittedPlacementRequest):
            return submitted
        key = self._placement_evidence_key(submitted, saved.assignment.destination, keys)
        return key if isinstance(key, placement.EvidenceNeeded) else self.host_evidence(key)

    def _assignment_state(self, saved: records.SavedPlacementAssignment, keys: PlacementEvidenceKeys | None = None
                          ) -> placement.AssignmentState:
        """Project placement lifetime without changing records or requesting evidence."""
        if isinstance(saved.state, placement.ClosedAssignment):
            return saved.state
        assignment = saved.assignment
        if assignment.destination.provider == "local":
            replay = self.ledger.get(assignment.episode)
            reservation = self.reservations.get(assignment.episode)
            if (replay is None or not isinstance(replay.reply, wire.Admitted)
                    or reservation is None or not isinstance(reservation.ending, NotEnding)
                    or reservation.reservation_id != replay.reply.reservation):
                return placement.ClosedAssignment("local reservation has ended")
            if isinstance(reservation.run, wire.RunIdentity) and not self._run_alive(reservation.run):
                return placement.ClosedAssignment("local run has ended")
            if isinstance(self._lifetime(reservation), gate.EndedStep):
                return placement.ClosedAssignment("local execution has ended")
        elif (self._provider_claim_released(saved, self._provider_release_evidence(saved, keys))
                and not self._awaits_mac_report(saved)):
            return placement.ClosedAssignment("provider claim released")
        return saved.state

    def _provider_claim_released(self, saved: records.SavedPlacementAssignment,
                                 evidence: placement.HostEvidence | placement.EvidenceNeeded | NoSubmittedPlacementRequest) -> bool:
        """Confirm claim release under the same rules for status, replay, and settlement."""
        assignment = saved.assignment
        if (assignment.destination.provider == "scaler" or is_mac_linux_guest(assignment.destination)
                or not isinstance(saved.state, placement.CurrentAssignment)
                or self.current_assignments.get(assignment.episode) != execution_identity.attempt_key(assignment.episode, assignment.attempt)
                or assignment.episode not in self.placement_requests):
            return False
        if self._claim_holder_ended(saved):
            return True
        if (not isinstance(evidence, placement.FreshHostEvidence)
                or any(claim.reference == saved.provider for claim in evidence.claims)):
            return False
        kept = next((claim for claim in evidence.cleanup_claims if claim.reference == saved.provider), None)
        if kept is not None:
            # Close the assignment and leave the claim and its fence for the next holder to check.
            owner = assignment.owner
            return (assignment.destination.provider == "mac" and kept.owner is placement.CleanupOwner.ENDED
                    and isinstance(saved.permission, placement.PermissionConsumed)
                    and evidence.probe_answered and evidence.observed_at > saved.permission.consumed_at
                    and self._confirmed_local_holder_ended(saved.holder) and owner.host == self.host
                    and not owner_may_be_live(self.proc.owner_start(owner.pid), owner.start_time)
                    and any(reference == kept.reference and isinstance(execution, execution_identity.ExecutionNotStarted)
                            for reference, execution in evidence.executions))
        report = saved.terminal_report
        if isinstance(report, placement.TerminalAttemptReport):
            if (assignment.destination.provider == "mac"
                    and isinstance(report.outcome, placement.AttemptCompleted)
                    and isinstance(report.path, placement.DispatchPathPending)):
                # The coordinator can continue with its next step after this holder exits.
                return (evidence.observed_at > report.received_at
                        and isinstance(saved.permission, placement.PermissionConsumed)
                        and isinstance(saved.provider, placement.ProviderClaimReference)
                        and self._confirmed_local_holder_ended(saved.holder)
                        and not self._start_pending(saved))
            return (isinstance(report.path, placement.DispatchPathSettled)
                and isinstance(report.outcome, placement.AttemptDeclined)
                and evidence.observed_at >= report.received_at)
        return ((self._ended_claim_holder(saved) or self._unconfirmed_holder_owner_ended(saved))
            and isinstance(saved.permission, placement.PermissionConsumed)
            and evidence.observed_at > saved.permission.consumed_at
            and not self._start_pending(saved))

    def _claim_holder_ended(self, saved: records.SavedPlacementAssignment) -> bool:
        """A provider claim whose holder and submitting owner ended frees its assignment.

        The Mac can keep the claim after its holder ends. The next claim for the scope takes it
        over and checks for leftovers. A live owner can still send a terminal report.
        A pending start requires provider evidence (`_provider_claim_released`).
        """
        return (not is_mac_linux_guest(saved.assignment.destination)
            and self._ended_claim_holder(saved)
            and not self._placement_owner_live(saved.assignment.owner)
            and not self._start_pending(saved))

    def _ended_claim_holder(self, saved: records.SavedPlacementAssignment) -> bool:
        return (saved.assignment.destination.provider != "local"
                and isinstance(saved.permission, placement.PermissionConsumed)
                and isinstance(saved.provider, placement.ProviderClaimReference)
                and isinstance(saved.holder, placement.ClaimHolderIdentity)
                and saved.holder.host == self.host
                and not self._live(wire.Owner(saved.holder.pid, saved.holder.start_time)))

    def _confirmed_local_holder_ended(self, holder: placement.ClaimHolderIdentity | placement.ClaimHolderUnconfirmed) -> bool:
        """Check the saved holder against a fresh process reading."""
        return (isinstance(holder, placement.ClaimHolderIdentity) and holder.host == self.host
                and not owner_may_be_live(self.proc.owner_start(holder.pid), holder.start_time))

    def _unconfirmed_holder_owner_ended(self, saved: records.SavedPlacementAssignment) -> bool:
        """A claim with no confirmed holder frees its assignment after its submitting owner ends.

        No holder process can be checked, so only fresh evidence without the claim releases it.
        Without this rule, the assignment stays current with no process behind it.
        """
        return (saved.assignment.destination.provider != "local"
                and isinstance(saved.provider, placement.ProviderClaimReference)
                and isinstance(saved.holder, placement.ClaimHolderUnconfirmed)
                and not self._placement_owner_live(saved.assignment.owner))

    def _recover_abandoned_attempt(self, request: wire.PlacementRequest) -> None:
        """Start settlement when the coordinator asks to replace a silent attempt."""
        for key, saved in self.assignments.items():
            assignment = saved.assignment
            if (assignment.episode == request.episode and assignment.owner == request.owner
                    and assignment.since == request.since and _holds_consumed_guest_slot(saved)
                    and isinstance(saved.provider, placement.ProviderClaimReference)
                    and isinstance(saved.terminal_report, placement.NoTerminalReport)
                    and self._confirmed_local_holder_ended(saved.holder)):
                _ = self._record_settlement_request(key, saved, GUEST_SETTLEMENT_REQUESTED)

        if request.episode not in self.placement_requests:
            return
        saved = self.assignments.get(self.current_assignments.get(request.episode, ""))
        if (saved is not None and not is_mac_linux_guest(saved.assignment.destination)
                and isinstance(saved.terminal_report, placement.NoTerminalReport)
                and isinstance(saved.state, placement.CurrentAssignment)
                and self._ended_claim_holder(saved) and self._next_claim_takes_over(saved)):
            # The coordinator reports a verdict or loss before it resubmits.
            report = self._lost_report(saved.assignment)
            self._close_for_report(replace(saved, terminal_report=report), report, persist_change=False)

    def _next_claim_takes_over(self, saved: records.SavedPlacementAssignment) -> bool:
        """A mac_test claim gives its kept claim and pending start to the next claim for its scope.

        A Hana claim does not: only recovery of the current attempt settles its started command.
        An unreadable target counts as no takeover, so the attempt stays current.
        """
        destination = saved.assignment.destination
        if destination.provider != "ssh":
            return destination.provider == "mac"
        transport = self._ssh_transport(saved)
        return transport is not None and not isinstance(transport, BoxTransport)

    def _ssh_transport(self, saved: records.SavedPlacementAssignment) -> ExecutionTransport | None:
        """The transport of an ssh assignment's target; None when the target is not ssh or cannot be read."""
        destination = saved.assignment.destination
        submitted = self.placement_requests.get(saved.assignment.episode)
        settings = (placement.ConfiguredProviderSettings() if submitted is None
                    else self._placement_settings(submitted, destination))
        try:
            with conf.report_key_changes():
                configuration = _provider_configuration()
                target = configuration.target(destination.target, settings)
                return configuration.transport(target) if isinstance(target, target_config.SshTarget) else None
        except (OSError, ValueError):
            return None

    def _lost_report(self, assignment: placement.PlacementAssignment) -> placement.TerminalAttemptReport:
        if assignment.destination.target == "cargo-aws":
            from scripts.aws_target import cargo_placement

            if (code := cargo_placement.saved_exit(assignment)) is not None:
                return placement.TerminalAttemptReport(placement.AttemptCompleted(code), placement.DispatchPathSettled(),
                                                       self.clock.now())
        return placement.TerminalAttemptReport(placement.AttemptDeclined("lost"), placement.DispatchPathSettled(),
                                               self.clock.now())

    def _start_pending(self, saved: records.SavedPlacementAssignment) -> bool:
        destination = saved.assignment.destination
        if destination.provider == "scaler":
            return True
        marked_guest = is_mac_linux_guest(destination) and saved.guest_proof_required
        if destination.provider == 'ssh' and not marked_guest:
            try:
                transport = self._ssh_transport(saved)
                if transport is None:
                    return True
                if isinstance(transport, BoxTransport):
                    from scripts.aws_target.hana_placement_adapter import gpu_claim_pending

                    return gpu_claim_pending(destination.target,
                        execution_identity.assigned_claim_id(saved.assignment.episode, saved.assignment.attempt))
            except (OSError, ValueError):
                return True
        return self._pending_start_path_exists(saved, guest_state_path=marked_guest)

    def _pending_start_path_exists(self, saved: records.SavedPlacementAssignment, *, guest_state_path: bool) -> bool:
        from scripts.mac_test import claim_state

        provider = saved.provider
        if not isinstance(provider, placement.ProviderClaimReference):
            return False
        target = saved.assignment.destination.target
        identity = claim_state.ClaimIdentity(provider.claim_id, provider.episode, provider.attempt)
        with conf.report_key_changes():
            try:
                paths = (claim_state.StatePaths(target_config.ssh_target_state_directory(target), target, platform="linux")
                         if guest_state_path else claim_state.state_paths(target))
                return claim_state.pending_start_exists(paths, identity)
            except (OSError, conf.Unusable):
                return True

    def _guest_settlement_ready_at(self, saved: records.SavedPlacementAssignment,
                                   proved_at: float | None) -> float | None:
        if proved_at is None or self._pending_start_path_exists(saved, guest_state_path=True):
            return None
        # The service confirms marker clearance only when it checks the path.
        return max(proved_at, self.clock.now())

    def _recovered_hana_dispatch(self, saved: records.SavedPlacementAssignment) -> wire.ExecutionReport | placement.NoTerminalReport:
        if self._ended_claim_holder(saved):
            _ = self._start_pending(saved)
            assignment = saved.assignment
            key = self.placement_host_keys.get((assignment.episode, assignment.destination))
            if key is not None and (reader := self.host_readers.get(key)) is not None:
                return reader.worker.recovered_dispatch(saved)
        return placement.NoTerminalReport()

    def _claim_holders(self) -> set[wire.Owner]:
        """The local holders of current provider claims, which the service watches."""
        return {wire.Owner(saved.holder.pid, saved.holder.start_time)
                for key, saved in self.assignments.items()
                if isinstance(saved.holder, placement.ClaimHolderIdentity) and saved.holder.host == self.host
                and (self.current_assignments.get(saved.assignment.episode) == key or _holds_consumed_guest_slot(saved))}

    def _placement_status(self, assignment: placement.PlacementAssignment, reason: str = "", *,
                          check_lifetime: bool = True) -> wire.DispatchStatus:
        saved = self._saved_assignment(assignment.episode, assignment.attempt)
        if isinstance(saved, status_wire.UnknownPlacementStatus):
            return wire.DispatchStatus(placement.UnknownAssignment(assignment.episode, assignment.attempt),
                placement.ClosedAssignment("unknown attempt"), placement.NoLaunchPermission("unknown attempt"), reason)
        state = self._assignment_state(saved) if check_lifetime else saved.state
        return wire.DispatchStatus(saved.assignment, state, saved.permission, reason, saved.retry)

    def _reused_guest_timeout(self, request: wire.PlacementRequest) -> str | None:
        submitted = self.placement_requests.get(request.episode)
        if submitted is None or submitted.owner != request.owner or submitted.since != request.since:
            return None
        assigned = self.assignments.get(self.current_assignments.get(request.episode, ""))
        if assigned is not None and assigned.assignment.owner == request.owner and assigned.assignment.since == request.since:
            return None
        blocking = [(key, saved) for key, saved in self.assignments.items()
                    if saved.assignment.episode == request.episode
                    and (saved.assignment.owner != request.owner or saved.assignment.since != request.since)
                    and is_mac_linux_guest(saved.assignment.destination)
                    and isinstance(saved.permission, placement.PermissionConsumed)]
        if not blocking:
            return None
        limit = _guest_wait_limit()
        deadline = submitted.since + limit if isinstance(limit, int) else submitted.since
        for key, saved in blocking:
            report = saved.terminal_report
            if isinstance(saved.state, placement.CurrentAssignment):
                now = self.clock.now()
                if now < deadline:
                    continue
                evidence_key = self.settlement_host_keys.get(key)
                reader = None if evidence_key is None else self.host_readers.get(evidence_key)
                proved_at = None if reader is None else reader.worker.observed_settlement_time(saved, key)
                ready_at = self._guest_settlement_ready_at(saved, proved_at)
                until = now if ready_at is None else ready_at
            elif (isinstance(report, placement.TerminalAttemptReport)
                  and isinstance(report.path, placement.DispatchPathSettled) and report.received_at >= request.since):
                until = report.received_at
            else:
                continue
            if until >= deadline:
                return _guest_wait_timeout(saved.assignment.attempt, limit)
        return None

    def _placement_waiting(self, request: wire.PlacementRequest) -> bool:
        if (not self._placement_owner_live(request.owner) or request.episode in self.current_assignments
                or self._reused_guest_timeout(request) is not None):
            return False
        return not any(saved.assignment.episode == request.episode
            and (_holds_consumed_guest_slot(saved) and not _guest_retry_applies(saved, request)
                 or _holds_scaler_slot(saved)
                 or isinstance(saved.state, placement.ClosedAssignment)
                 and saved.state.reason in ("completed", "cancelled")
                 and _placement_history_applies(saved, request))
            for saved in self.assignments.values())

    def _forget_waiting_placement(self, request: wire.PlacementRequest) -> None:
        self._end_placement_rank(request)
        del self.placement_requests[request.episode]
        _ = self.placement_request_digests.pop(request.episode, None)
        _ = self.pinned_episodes.pop(request.episode, None)
        _ = self.placement_received_at.pop(request.episode, None)
        _ = self.placement_heard_at.pop(request.episode, None)
        _ = self.prerequisites.pop(request.episode, None)
        _ = self.placement_eligibility.pop(request.episode, None)
        self._remove_waiter(self.waiters.get(request.episode), claim_disposition=WaiterClaimDisposition.RETURN)

    def _retire_previous_verify_wait(self, request: wire.PlacementRequest) -> None:
        """End the earlier wait when the same Verify coordinator asks for its next step."""
        verify = request.identity.verify
        if not isinstance(verify, records.VerifyCall) or not isinstance(request.purpose, placement.NormalStep):
            return
        place = self.places.get(_place_key(request.owner, request.since))
        if place is None or (previous := self.placement_requests.get(place.episode)) is None:
            return
        # A copied Verify step can omit its run identity.
        matches_run = (previous.run == request.run or isinstance(previous.run, wire.NoRun)
                       or isinstance(request.run, wire.NoRun))
        earlier = previous.identity.verify
        if (previous.owner == request.owner and matches_run
                and isinstance(previous.purpose, placement.NormalStep)
                and isinstance(earlier, records.VerifyCall) and (earlier.verb, earlier.call) == (verify.verb, verify.call)
                and self._placement_waiting(previous)):
            # A failed placement client can leave a wait after its step ends.
            self._forget_waiting_placement(previous)

    def _placement_admission(self, request: wire.PlacementRequest) -> wire.AdmitRequest | wire.LaunchRequest:
        identity = request.identity
        owner = wire.Owner(request.owner.pid, request.owner.start_time)
        local = request.local
        if isinstance(local, wire.LocalAdmissionUnavailable):
            return wire.LaunchRequest(request.episode, owner, request.since, identity, request.profile)
        return wire.AdmitRequest(request.episode, owner, local.argv, local.cwd, request.since, local.sidecar,
            identity, local.call, local.test_width, request.profile, local.fresh_test, local.token_back_at, request.run,
            session=request.constraints.session, trace_sampling=local.trace_sampling,
            memory_kill_retry=local.memory_kill_retry, plan=request.plan)

    def _placement_row(self, request: wire.PlacementRequest, *,
                       landing: LandingTest | OrdinaryTest = ORDINARY_TEST) -> records.Waiter:
        admission = self._placement_admission(request)
        place = self.places.get(_place_key(admission.owner, admission.since), records.NoWaiter())
        row = self._row(admission, place, landing=landing)
        if isinstance(request.run, wire.RunIdentity):
            row["build_run"] = _live_run(request.run)
        row["route"] = request.route
        prerequisite = self.prerequisites.get(request.episode, placement.TokenRequired())
        if isinstance(prerequisite, placement.TokenRequired):
            row["token_left_at"] = row.get("token_left_at", request.since)
            _ = row.pop("token_back_at", None)
        else:
            _ = row.pop("token_left_at", None)
            _ = row.pop("token_back_at", None)
        return row

    def _target_retry(self, request: wire.PlacementRequest,
                      destination: placement.PlacementDestination, keys: PlacementEvidenceKeys
                      ) -> placement.RetryDecision | placement.EvidenceNeeded | RetryAfterAvailability | placement.TemporaryExclusion:
        guest = is_mac_linux_guest(destination)
        if guest and any(_guest_retry_applies(saved, request) for saved in self.assignments.values()):
            return placement.DoNotRetry(MAC_LINUX_START_UNCONFIRMED)
        saved = next((saved for saved in reversed(self.assignments.values())
            if saved.assignment.destination == destination and isinstance(saved.state, placement.ClosedAssignment)
            and _placement_history_applies(saved, request)), None)
        if saved is None:
            return placement.RetryAt(0)
        retry = saved.retry
        report = saved.terminal_report
        if (isinstance(report, placement.TerminalAttemptReport)
                and isinstance(report.outcome, (placement.AttemptDeclined, placement.PrelaunchRefused))
                and placement.spending_refusal(destination, report.outcome.reason)):
            reason = report.outcome.reason
            if isinstance(request.constraints.selection, placement.PinnedHost):
                return placement.DoNotRetry(reason)
            # A saved final refusal uses the original report time after a reload.
            if isinstance(retry, placement.DoNotRetry) and retry.reason == reason:
                kind = report.outcome.decline_kind if isinstance(report.outcome, placement.PrelaunchRefused) else "temporary"
                retry = placement.retry_decision(destination, reason, report.received_at, self._decline_wait_seconds(), kind)
            if isinstance(retry, placement.RetryAt):
                if self.clock.now() < retry.deadline:
                    return placement.TemporaryExclusion(reason)
                spending = self._aws_gate_spending(COUNTED_IN_DAILY_LIMIT, run=placement.SpendingRun.HANA)
                if not isinstance(spending, placement.AllowedHost):
                    return spending or placement.TemporaryExclusion(reason)
        if destination.target == "cargo-aws":
            return retry
        # A guest retry after settlement can reuse the current availability reading.
        if (isinstance(retry, placement.RetryAt)
                and (destination.provider == "scaler" or guest)
                and isinstance(report, placement.TerminalAttemptReport)
                and (isinstance(report.outcome, placement.PrelaunchRefused)
                     or isinstance(report.outcome, placement.AttemptDeclined)
                     and report.outcome == placement.AWS_GATE_MACHINE_FAILURE)
                and not (guest and report.outcome == GUEST_SETTLED_WITHOUT_START)):
            # The decline wait closes the target first; after it, the target needs a reading taken after the decline.
            if retry.deadline > self.clock.now():
                if destination.provider == "scaler":
                    return placement.TemporaryExclusion(report.outcome.reason)
                return retry
            return RetryAfterAvailability(report.received_at, report.outcome.reason)
        if (isinstance(retry, placement.DoNotRetry) and retry.reason in placement.SETTINGS_REFUSAL_REASONS
                and saved.state == placement.ClosedAssignment(retry.reason)):
            generation = (saved.refusal_settings if isinstance(saved.refusal_settings, records.RefusalSettings)
                          else saved.assigned_settings_generation)
            key = self._placement_evidence_key(request, destination, keys)
            if isinstance(key, placement.EvidenceNeeded):
                return key
            if (isinstance(generation, placement.UnknownAssignedSettingsGeneration)
                    or generation.digest != key.configuration_generation):
                return placement.RetryAt(0)
        return retry

    def retained_claim_eligibility(self, episode: str, destination: placement.PlacementDestination,
                                    evidence: placement.FreshHostEvidence, allowed: placement.AllowedHost
                                    ) -> placement.HostEligibility:
        """Keep a step off a provider resource that a retained claim still holds.

        A cleanup claim whose owner ended lets one step through when the probe finds no process for it.
        Other steps wait while that step holds an open assignment on the same resource. The same rule
        holds for a Mac claim of an attempt that ended as unreachable, for example after a lost link.
        After each other refusal the steps wait until the claim goes.
        """
        from scripts.mac_test.mac_test import scopes_overlap

        if is_box_destination(destination):
            return allowed
        retained = tuple((attempt, report.received_at) for attempt in self.assignments.values()
            for report in (attempt.terminal_report,)
            if isinstance(attempt.state, placement.ClosedAssignment)
            and isinstance(report, placement.TerminalAttemptReport)
            and isinstance(report.outcome, BeforeLaunchRefusal)
            and not (report.outcome == GUEST_SETTLED_WITHOUT_START
                     and is_mac_linux_guest(attempt.assignment.destination))
            and isinstance(attempt.provider, placement.ProviderClaimReference)
            and attempt.provider.provider == destination.provider and attempt.provider.target == destination.target
            and scopes_overlap(attempt.provider.scope, destination.scope, mac=destination.provider == "mac"))
        open_steps = tuple(saved for saved in self.assignments.values()
                           if saved.assignment.episode != episode and isinstance(saved.state, placement.CurrentAssignment)
                           and same_remote_resource(saved.assignment.destination, destination))

        def owner_ended(claim: placement.AdoptedProviderClaim | placement.RetainedCleanupClaim) -> bool:
            if isinstance(claim, placement.RetainedCleanupClaim):
                return claim.owner is placement.CleanupOwner.ENDED
            return destination.provider == "mac" and self._confirmed_local_holder_ended(claim.holder)

        def taker_open(claim: placement.ProviderClaimReference) -> bool:
            # The ended step that left the claim is not a taker when the probe shows no start for the claim (L3119).
            # A step of another repository does not take over the claim, so it does not hold the claim (L3119).
            return any(scopes_overlap(saved.assignment.destination.scope, claim.scope, mac=destination.provider == "mac")
                       and not (self._left_claim(saved, claim) and self._claim_not_started(evidence, claim))
                       for saved in open_steps)

        for claim in (*evidence.cleanup_claims, *evidence.claims):
            if not scopes_overlap(claim.reference.scope, destination.scope, mac=destination.provider == "mac"):
                continue
            refused = tuple(attempt for attempt, _ in retained if attempt.provider == claim.reference)
            if not refused and not isinstance(claim, placement.RetainedCleanupClaim):
                continue
            if (not owner_ended(claim) or taker_open(claim.reference)
                    or self._observed_claim_process(evidence, claim.reference)
                    or any(attempt.state != placement.ClosedAssignment("unreachable") for attempt in refused)):
                return placement.TemporaryExclusion("busy")
        if evidence.observed_at < max((item[1] for item in retained), default=float("-inf")):
            return placement.EvidenceNeeded("provider evidence predates the retained claim report")
        return allowed

    def _left_claim(self, saved: records.SavedPlacementAssignment, claim: placement.ProviderClaimReference) -> bool:
        """True when the step held this claim, and its holder and its owner ended: the claim is left for cleanup."""
        return (saved.provider == claim and self._ended_claim_holder(saved)
                and not self._placement_owner_live(saved.assignment.owner))

    @staticmethod
    def _claim_not_started(evidence: placement.FreshHostEvidence, claim: placement.ProviderClaimReference) -> bool:
        return any(reference == claim and isinstance(execution, execution_identity.ExecutionNotStarted)
                   for reference, execution in evidence.executions)

    @staticmethod
    def _observed_claim_process(evidence: placement.FreshHostEvidence, claim: placement.ProviderClaimReference) -> bool:
        return any(reference == claim and isinstance(execution, execution_identity.ObservedExecution)
                   for reference, execution in evidence.executions)

    def _wait_for_new_host_evidence(self, key: placement.HostEvidenceKey, reason: str) -> placement.EvidenceNeeded:
        # A cached reading can have no reader. Start one so the step does not wait for expiry.
        if isinstance(self.last_usable_configuration, records.MemoryConfig):
            _ = self._host_evidence_reader(key, self.last_usable_configuration.waiting_pass_seconds)
        return placement.EvidenceNeeded(reason)

    def _candidate_eligibility(self, request: wire.PlacementRequest, keys: PlacementEvidenceKeys,
                               mac_busy_refusals: Mapping[str, float], *, slots_used: int | None = None
                               ) -> tuple[tuple[placement.CandidateEligibility, ...], placement.ResourceHolder,
                                          dict[placement.PlacementDestination, placement.ResourceHolder]]:
        result: list[placement.CandidateEligibility] = []
        local_holder: placement.ResourceHolder = placement.ResourceHolderUnknown()
        provider_holders: dict[placement.PlacementDestination, placement.ResourceHolder] = {}
        current = self._current_fixed_eligibility(request)
        automatic_gate = uses_automatic_gate_targets(request)
        for candidate in request.constraints.candidates:
            destination = candidate.destination
            permitted: placement.HostEligibility = candidate.eligibility
            # An automatic gate keeps its switched-off scaler in the request so it can take a later grant.
            if (automatic_gate and destination.provider == "scaler" and isinstance(permitted, placement.FixedExclusion)
                    and permitted.reason in ("off", placement.CLOUD_GATE_OFF_REASON)):
                permitted = placement.AllowedHost()
            # A waiting step keeps the set of places; their fixed eligibility comes from the live configuration.
            if (destination.provider != "scaler" and isinstance(candidate.settings, placement.ConfiguredProviderSettings)
                    and (live := current.get(destination.target)) is not None):
                permitted = live
            selection = request.constraints.selection
            retry = self._target_retry(request, destination, keys)
            if isinstance(selection, placement.PinnedHost) and selection.target != destination.target:
                permitted = placement.FixedExclusion("another target is pinned")
            elif isinstance(selection, placement.MacOnlyHost) and destination.provider != "mac":
                permitted = placement.FixedExclusion("only the Mac is selected")
            elif isinstance(retry, placement.EvidenceNeeded):
                permitted = retry
            elif isinstance(retry, placement.DoNotRetry):
                permitted = placement.FixedExclusion(retry.reason)
            elif isinstance(retry, placement.TemporaryExclusion):
                permitted = retry
            elif isinstance(retry, placement.RetryAt) and retry.deadline > self.clock.now():
                permitted = placement.TemporaryExclusion(placement.RETRY_DEADLINE_WAIT)
            if (isinstance(permitted, placement.AllowedHost) and is_mac_linux_guest(destination)
                    and isinstance(state := self.mac_linux_state, MacLinuxStateUnavailable)):
                permitted = placement.FixedExclusion(state.reason)
            if isinstance(permitted, placement.AllowedHost) and destination.provider in ("mac", "ssh"):
                hold, holder = self._remote_target_hold(destination, request.constraints.session, request.owner)
                if not isinstance(hold, placement.AllowedHost):
                    permitted = hold
                    provider_holders[destination] = holder
            lane: placement.HostEligibility = placement.AllowedHost()
            scaler_backoff = automatic_gate and destination.provider == "scaler" and (
                isinstance(retry, placement.TemporaryExclusion) and permitted is retry)
            if isinstance(permitted, placement.AllowedHost) or scaler_backoff:
                try:
                    lane = self._lane_eligibility(request, destination)
                except conf.Unusable as error:
                    lane = placement.EvidenceNeeded(str(error))
            if isinstance(permitted, placement.AllowedHost) and (not automatic_gate or isinstance(lane, placement.AllowedHost)):
                evidence = self._request_host_evidence(request, destination, keys)
                if isinstance(evidence, placement.FreshHostEvidence):
                    if destination.provider == "local":
                        local_holder = evidence.holder
                    else:
                        provider_holders[destination] = evidence.holder
                permitted = (evidence.eligibility if isinstance(evidence, placement.FreshHostEvidence)
                             else placement.EvidenceNeeded(evidence.reason))
                if (automatic_gate and destination.provider == "scaler"
                        and isinstance(permitted, placement.FixedExclusion)
                        and permitted.reason in ("off", placement.CLOUD_GATE_OFF_REASON)):
                    permitted = placement.TemporaryExclusion(permitted.reason)
                if (isinstance(retry, RetryAfterAvailability) and isinstance(evidence, placement.FreshHostEvidence)
                        and isinstance(permitted, placement.AllowedHost) and evidence.observed_at <= retry.declined_at):
                    permitted = self._wait_for_new_host_evidence(evidence.key, "provider availability predates the decline")
                if (destination.provider == "mac" and isinstance(evidence, placement.FreshHostEvidence)
                        and permitted == placement.TemporaryExclusion("blocked")):
                    # The live check above reads the same block record and found no block, so the block ended after this reading.
                    permitted = self._wait_for_new_host_evidence(evidence.key, "the Mac reading predates the end of the block")
                if (destination.provider == "mac"
                        and (refused_at := mac_busy_refusals.get(destination.host)) is not None
                        and not isinstance(evidence, placement.EvidenceNeeded) and evidence.observed_at <= refused_at):
                    if isinstance(evidence, placement.FreshHostEvidence):
                        _ = self._wait_for_new_host_evidence(evidence.key, "the Mac reading predates the busy refusal")
                    if isinstance(permitted, (placement.AllowedHost, placement.EvidenceNeeded)):
                        permitted = placement.TemporaryExclusion("busy")
                if (is_mac_linux_guest(destination) and isinstance(retry, RetryAfterAvailability)
                        and retry.reason == MAC_LINUX_NO_ANSWER and isinstance(permitted, placement.EvidenceNeeded)):
                    permitted = placement.TemporaryExclusion(MAC_LINUX_NO_ANSWER)
                if (destination.provider == "scaler" and isinstance(permitted, placement.AllowedHost)
                        and self._cloud_slots_full(slots_used)):
                    permitted = CLOUD_SLOTS_FULL
                if isinstance(evidence, placement.FreshHostEvidence) and isinstance(permitted, placement.AllowedHost):
                    permitted = self.retained_claim_eligibility(request.episode, destination, evidence, permitted)
                    if isinstance(permitted, placement.EvidenceNeeded):
                        permitted = self._wait_for_new_host_evidence(evidence.key, permitted.reason)
                fence = self.mac_outages.get(destination.target)
                if fence is not None:
                    after_outage = (evidence if isinstance(evidence, placement.FreshHostEvidence)
                                    and evidence.observed_at > fence.reported_at else None)
                    if not fence.recovery_observed:
                        if after_outage is not None and after_outage.probe_answered:
                            self.mac_outages[destination.target] = replace(fence, recovery_observed=True)
                        elif not isinstance(permitted, placement.FixedExclusion):
                            permitted = placement.TemporaryExclusion(placement.MAC_OUTAGE_WAIT)
                    elif (after_outage is None and isinstance(permitted, placement.AllowedHost)
                          and isinstance(evidence, placement.FreshHostEvidence)):
                        permitted = self._wait_for_new_host_evidence(evidence.key, "the target reading predates the outage")
                    elif (isinstance(permitted, placement.AllowedHost)
                          and isinstance(evidence, placement.FreshHostEvidence)
                          and evidence.key.mac_switch_check is target_config.MacSwitchCheck.AT_LAUNCH_PERMISSION
                          and not evidence.probe_answered):
                        permitted = placement.TemporaryExclusion(placement.MAC_OUTAGE_WAIT)
            if not isinstance(lane, placement.AllowedHost) and (not scaler_backoff or lane in (
                    placement.TemporaryExclusion("off"), placement.TemporaryExclusion(placement.LANE_CLOSED))):
                permitted = lane
            if is_mac_linux_guest(destination):
                pair = (request.episode, destination)
                if isinstance(permitted, placement.EvidenceNeeded):
                    from scripts.build_targets.mac_linux import GUEST_REF_TIMEOUT_SECONDS

                    now = self.clock.monotonic()
                    deadline = self.mac_linux_read_deadlines.setdefault(pair, now + GUEST_REF_TIMEOUT_SECONDS)
                    if now >= deadline:
                        permitted = placement.TemporaryExclusion(MAC_LINUX_NO_ANSWER)
                else:
                    _ = self.mac_linux_read_deadlines.pop(pair, None)
            result.append(placement.CandidateEligibility(destination, permitted))
        return self._aws_first(request, tuple(result)), local_holder, provider_holders

    def _current_fixed_eligibility(self, request: wire.PlacementRequest
                                   ) -> dict[str, placement.AllowedHost | placement.FixedExclusion]:
        """Read each target's fixed eligibility from the live configuration once per pass (List 2602)."""
        if request.identity.gate_targets is not None:
            # A gate builds each candidate pinned and reads its own switches each pass (_aws_first).
            return {}
        cache = _provider_configuration().fixed_eligibility
        if (current := cache.get(request.episode)) is None:
            from scripts.build_targets.build_targets import current_fixed_eligibility

            current = cache[request.episode] = current_fixed_eligibility(request.constraints, request.route,
                self.repository_identities)
        # A later request for the same episode can add the macOS fact.
        if exclusion := _macos_exclusion(request, "cargo-aws"):
            return {**current, "cargo-aws": exclusion}
        return current

    @staticmethod
    def _aws_first(request: wire.PlacementRequest, candidates: tuple[placement.CandidateEligibility, ...]
                   ) -> tuple[placement.CandidateEligibility, ...]:
        """Hold backup targets while the registry permits new AWS gates."""
        from scripts.build_targets.gate_targets import AWS_FIRST_REASON, gate_scalers, local_only_flag, scaler_gate_exclusion

        command = request.constraints.command
        targets = request.identity.gate_targets
        if "no-handoff" in request.identity.facts or isinstance(request.constraints.selection, placement.PinnedHost):
            # A producer pinned this run: it goes to the permitted machine (L2602 part a).
            return candidates
        automatic = uses_automatic_gate_targets(request)
        if (not automatic and command_program(command) not in GATE_SCRIPTS) or local_only_flag(command) is not None:
            return candidates
        registry = _provider_configuration().read("build_targets")
        try:
            scalers = gate_scalers(registry)
        except conf.Unusable:
            return candidates
        names = {target.name for target in scalers}
        if (targets is None and profile_repository_name(request.profile) != records.CLOUD_GATE_REPOSITORY
                and not any(candidate.destination.provider == "scaler" and candidate.destination.target in names
                            for candidate in candidates)):
            return candidates
        open_scalers = {target.name for target in scalers if not scaler_gate_exclusion(registry, target)}
        if not open_scalers:
            return candidates
        waits = placement.TemporaryExclusion(AWS_FIRST_REASON)
        return tuple(candidate if (candidate.destination.provider == "scaler"
                                   and candidate.destination.target in open_scalers)
                     or isinstance(candidate.eligibility, placement.FixedExclusion)
                     else replace(candidate, eligibility=waits) for candidate in candidates)

    def _local_placement_eligibility(self, request: wire.PlacementRequest) -> placement.HostEligibility:
        if isinstance(request.local, wire.LocalAdmissionContext) and isinstance(request.purpose, placement.NormalStep):
            return next((candidate.eligibility for candidate in self.placement_eligibility.get(request.episode, ())
                         if candidate.destination.provider == "local"),
                        placement.FixedExclusion("no local candidate"))
        return placement.FixedExclusion("local admission is unavailable")

    def _replaces_lost_mac_attempt(self, request: wire.PlacementRequest,
                                   destination: placement.PlacementDestination) -> bool:
        """Match a Mac retry to an authorized attempt that its coordinator reported lost."""
        if destination.provider != "mac":
            return False
        return any(saved.state == placement.ClosedAssignment("lost")
            and isinstance(saved.permission, placement.PermissionConsumed)
            and isinstance(report := saved.terminal_report, placement.TerminalAttemptReport)
            and isinstance(report.outcome, placement.AttemptLost)
            and report.outcome.evidence is placement.MacOutage.MAC_STATUS_MISSING
            and (saved.assignment.episode, saved.assignment.owner, saved.assignment.since,
                 saved.assignment.source_key, saved.assignment.destination)
            == (request.episode, request.owner, request.since, request.constraints.source_key, destination)
            for saved in self.assignments.values())

    @staticmethod
    def _lane_repository(request: wire.PlacementRequest, destination: placement.PlacementDestination) -> str:
        """The repository name in the lane key of this destination, or empty when the queue does not know it."""
        from scripts.mac_test.eligibility import KnownRepository
        from scripts.mac_test.claim_state import RepositoryScope

        if destination.provider == "local":
            name = profile_repository_name(request.profile)
        elif destination.provider == "scaler" or is_mac_linux_guest(destination):
            name = "claude_commands"
        elif isinstance(destination.scope, RepositoryScope):
            name = KnownRepository(destination.scope.name, destination.scope.key).policy_name
        else:
            name = ""
        return "" if name == "unknown" or Path(name).is_absolute() else name

    def _lane_eligibility(self, request: wire.PlacementRequest, destination: placement.PlacementDestination
                          ) -> placement.AllowedHost | placement.FixedExclusion | placement.TemporaryExclusion:
        """Check the current lane and the switch for new work."""
        registry = _provider_configuration().read("build_targets")
        guest = is_mac_linux_guest(destination)
        off = "mac_linux_off" if guest else "off"
        # Only a gate request carries gate targets; the queue reads no program name (List 2760).
        recover_switch = guest and request.identity.gate_targets is None
        name = self._lane_repository(request, destination)
        if name:
            key = target_config.lane_key(destination.target, name)
            if target_config.lane_key_is_missing(registry, key):
                return placement.FixedExclusion(target_config.MissingLane(key).reason())
        try:
            if (not target_config.target_enabled(registry, destination.target,
                    missing=conf.UseConfiguredValue.CURRENT, recover_missing=recover_switch)
                    and not self._replaces_lost_mac_attempt(request, destination)):
                return placement.TemporaryExclusion(off)
        except conf.Unusable as error:
            return placement.TemporaryExclusion(f"{off}. {error}")
        if name:
            closed = off if guest else placement.LANE_CLOSED
            try:
                if isinstance(target_config.lane_limit(registry, destination.target, name, required=True),
                              target_config.ClosedLane):
                    if destination.provider == "local" and request.identity.gate_targets is None:
                        # A closed local lane keeps ordinary steps out of its line (List 2760). A step with no other
                        # place then has only fixed exclusions, so it ends at once (List 2754).
                        return placement.FixedExclusion(
                            f"the {target_config.lane_repository_name(name)} lane on {destination.target} is 0")
                    return placement.TemporaryExclusion(closed)
            except conf.Unusable as error:
                return placement.TemporaryExclusion(f"{closed}. {error}")
        if destination.provider == "scaler":
            from scripts.aws_target.config import lane_spot_limits

            try:
                _ = lane_spot_limits(registry, f"{destination.target}.claude_commands")
            except conf.Unusable as error:
                return placement.TemporaryExclusion(f"AWS prelaunch evidence is unavailable. {error}")
        return placement.AllowedHost()

    def _can_hold_local_place(self, request: wire.PlacementRequest) -> bool:
        selection, route = request.constraints.selection, request.route
        return (isinstance(request.local, wire.LocalAdmissionContext)
            and isinstance(request.purpose, placement.NormalStep)
            and not isinstance(selection, placement.MacOnlyHost)
            and not isinstance(route, target_config.MacOnly)
            and any(candidate.destination.provider == "local"
                    and isinstance(candidate.eligibility, placement.AllowedHost)
                    and (not isinstance(selection, placement.PinnedHost) or selection.target == candidate.destination.target)
                    and (not isinstance(route, target_config.PinnedTarget) or route.target == candidate.destination.target)
                    for candidate in request.constraints.candidates))

    def _release_unclaimed_remote_slots(self, request: wire.PlacementRequest) -> None:
        """Release the run's unclaimed slots when remote placement begins without a hold."""
        run = request.run
        if not isinstance(run, wire.RunIdentity) or request.profile.step == "doc":
            return
        for key, slot in list(self.slots.items()):
            if (isinstance(slot, records.BetweenStepsSlot) and isinstance(slot.lifetime, records.TimedHold)
                    and slot.run == _live_run(run)):
                del self.slots[key]

    def _end_plan_slots(self, run: wire.RunIdentity | wire.NoRun, plan: records.StepPlan | records.NoStepPlan,
                        *, end: bool = False) -> None:
        if not isinstance(run, wire.RunIdentity) or (isinstance(plan, records.NoStepPlan) and not end):
            return
        for key, state in list(self.slots.items()):
            slot = gate.between_steps(state)
            if (slot.run == _live_run(run) and isinstance(lifetime := slot.lifetime, records.PlannedHold)
                    and (end or isinstance(plan, records.StepPlan) and plan.number >= lifetime.plan.number)):
                del self.slots[key]

    def _end_remote_start_hold(self, request: wire.PlacementRequest,
                               saved: records.SavedPlacementAssignment) -> records.SavedPlacementAssignment:
        hold = saved.remote_start_hold
        if (isinstance(hold, records.RemoteStartHold)
                or (isinstance(hold, records.RemoteStartHoldUnrecorded)
                    and saved.assignment.destination.provider != "local" and self._can_hold_local_place(request))):
            return replace(saved, remote_start_hold=records.RemoteStartHoldEnded())
        return saved

    def _update_remote_start_hold(self, request: wire.PlacementRequest, key: str,
                                  saved: records.SavedPlacementAssignment, remote_start_hold_seconds: int) -> bool:
        if (saved.assignment.destination.provider == "local"
                or not isinstance(saved.state, placement.CurrentAssignment)):
            return False
        if isinstance(saved.permission, placement.PermissionConsumed):
            evidence = self.execution_evidence.get(key)
            host_key = self.placement_host_keys.get((request.episode, saved.assignment.destination))
            host_evidence = self.host_evidence(host_key) if host_key is not None else None
            if (isinstance(saved.confirmed_guest_start, records.ConfirmedGuestStart)
                    or isinstance(saved.guest_start, execution_identity.GuestExecution)
                    or isinstance(evidence, execution_identity.ObservedExecution)
                    or aws_box_started(request, saved)
                    or isinstance(host_evidence, placement.FreshHostEvidence)
                    and any(reference == saved.provider and isinstance(execution, execution_identity.ObservedExecution)
                            for reference, execution in host_evidence.executions)):
                # A Mac mend runner can still report busy. Keep its rank until the step ends.
                if not (saved.assignment.destination.provider == "mac" and request.profile.step == "mend"
                        and isinstance(request.run, wire.RunIdentity)):
                    self._end_placement_rank(request)
                self.assignments[key] = self._end_remote_start_hold(request, saved)
                return False
            if _holds_consumed_guest_slot(saved):
                self.assignments[key] = self._end_remote_start_hold(request, saved)
                return False
        hold = saved.remote_start_hold
        if isinstance(hold, records.RemoteStartHoldEnded):
            return False
        if not self._can_hold_local_place(request):
            self.assignments[key] = self._end_remote_start_hold(request, saved)
            return False
        now = self.clock.now()
        if isinstance(hold, records.RemoteStartHoldUnrecorded):
            hold = records.RemoteStartHold(now + remote_start_hold_seconds)
            self.assignments[key] = replace(saved, remote_start_hold=hold)
        if now < hold.deadline:
            return True
        self.assignments[key] = self._end_remote_start_hold(request, saved)
        return False

    def _prune_host_evidence(self) -> None:
        active = {episode for episode, request in self.placement_requests.items()
                  if episode in self.current_assignments or self._placement_waiting(request)}
        active.update(saved.assignment.episode for saved in self.assignments.values() if _holds_consumed_guest_slot(saved))
        self.placement_host_keys = {pair: key for pair, key in self.placement_host_keys.items()
                                    if pair[0] in active
                                    and (pair[1].provider != "local" or pair[0] in self.waiters
                                         or pair[0] not in self.current_assignments)}
        needed = set(self.placement_host_keys.values()) | set(self.settlement_host_keys.values())
        for pair in tuple(self.mac_linux_read_deadlines):
            if pair[0] not in active:
                del self.mac_linux_read_deadlines[pair]
        for key in set(self.host_readers) - needed:
            reader = self.host_readers.pop(key)
            reader.worker.remove(key)
            _ = self.host_observations.pop(key, None)
            _ = self.mac_busy_expedited_at.pop(key, None)
        for key in self.host_requests.keys() - self.host_readers.keys():
            if key not in needed or not isinstance(self.host_observations.get(key), placement.FreshHostEvidence):
                _ = self.host_requests.pop(key, None)

    def _prepare_placements(self, keys: PlacementEvidenceKeys, remote_start_hold_seconds: int, slots_used: int
                            ) -> dict[str, float]:
        """Refresh provider evidence and prepare waiting placement rows on the loop thread."""
        self._refresh_host_observations()
        # Keep the current holder label without retaining local process evidence.
        self.local_hold_holders.clear()
        self.provider_hold_holders.clear()
        mac_busy_refusals: dict[str, float] = {}
        for saved in self.assignments.values():
            destination = saved.assignment.destination
            if destination.provider == "local":
                continue
            refusal = _mac_busy_refusal(destination, saved.terminal_report)
            if isinstance(refusal, MacBusyRefusal):
                host = destination.host
                refused_at = refusal.received_at
                mac_busy_refusals[host] = max(mac_busy_refusals.get(host, refused_at), refused_at)
            submitted = self.placement_requests.get(saved.assignment.episode)
            if submitted is not None and (submitted.episode in self.current_assignments
                    or self._placement_waiting(submitted)):
                _ = self._request_host_evidence(submitted, destination, keys)
        prepared: set[str] = set()
        for request in tuple(self.placement_requests.values()):
            if self.placement_requests.get(request.episode) is not request:
                continue
            key = self.current_assignments.get(request.episode, "")
            saved = self.assignments.get(key)
            if not self._placement_owner_live(request.owner):
                self._end_placement_rank(request)
                if saved is not None:
                    if (saved.assignment.destination.provider != "scaler"
                            and isinstance(saved.permission, placement.PermissionAvailable) and not self._start_pending(saved)):
                        self._close_placement(saved, "cancelled", placement.DoNotRetry("coordinator ended"))
                    else:
                        self.assignments[key] = self._end_remote_start_hold(request, saved)
                continue
            pending_remote = saved is not None and self._update_remote_start_hold(
                request, key, saved, remote_start_hold_seconds)
            if not pending_remote and not self._placement_waiting(request):
                continue
            # An earlier request in this pass can take one of the named places.
            if (refusal := self._replace_option_refusal(request.run, request.identity,
                                                        profile_repository_name(request.profile))) is not None:
                self._forget_waiting_placement(request)
                place_key = _place_key(request.owner, request.since)
                if (place := self.places.get(place_key)) is not None and place.episode == request.episode:
                    del self.places[place_key]
                replay_key = self._placement_replacement_key(request.episode, request.owner)
                self.placement_replacements[replay_key] = ReplayEntry(refusal, self.clock.now())
                continue
            candidates, local_holder, provider_holders = self._candidate_eligibility(
                request, keys, mac_busy_refusals, slots_used=slots_used)
            self.placement_eligibility[request.episode] = candidates
            self.local_hold_holders[request.episode] = local_holder
            self.provider_hold_holders[request.episode] = provider_holders
            admission = self._placement_admission(request)
            landing = landing_test(admission, self.proc.path, NO_CONNECTION, placed=True)
            row = self._placement_row(request, landing=landing)
            self._save_place(request, row, landing=landing)
            if isinstance(admission, wire.AdmitRequest):
                prepared.add(request.episode)
                previous = self.waiters.get(request.episode)
                claim = previous.continuation_claim if previous is not None else NoContinuationClaim()
                if previous is not None and isinstance(previous.connection, Connection):
                    self._remove_waiter(previous, claim_disposition=WaiterClaimDisposition.TRANSFER)
                waiting = WaitingAdmission(admission, row, NO_CONNECTION, continuation_claim=claim, landing=landing)
                self.waiters[request.episode] = waiting
                self._run_place(admission, row, tuple(dict.fromkeys(
                    candidate.destination.target for candidate in request.constraints.candidates
                    if not isinstance(candidate.eligibility, placement.FixedExclusion))))
        for episode, waiting in tuple(self.waiters.items()):
            if episode in self.placement_requests and episode not in prepared:
                self._remove_waiter(waiting)
        self._prune_host_evidence()
        return mac_busy_refusals

    def _new_assignment(self, request: wire.PlacementRequest,
                        destination: placement.PlacementDestination, remote_start_hold_seconds: int
                        ) -> placement.PlacementAssignment:
        assignment = placement.PlacementAssignment(request.episode, uuid.uuid4().hex, destination,
            request.constraints.source_key, request.owner, request.constraints.session, request.since)
        key = execution_identity.attempt_key(request.episode, assignment.attempt)
        evidence_key = self.placement_host_keys[(request.episode, destination)]
        hold = (records.RemoteStartHold(self.clock.now() + remote_start_hold_seconds)
                if destination.provider != "local" and self._can_hold_local_place(request)
                else records.RemoteStartHoldUnrecorded())
        claim = (placement.assigned_claim_reference(assignment) if destination.provider == "scaler"
                 else placement.NoProviderClaim())
        candidates = self._placement_candidate_reading(request)
        if request.identity.gate_targets is not None:
            candidates = self._with_placement_candidate_waits(request.episode, candidates, for_queue_row=True)
        self.assignments[key] = records.SavedPlacementAssignment(assignment, provider=claim,
            assigned_settings_generation=placement.AssignedSettingsGeneration(evidence_key.configuration_generation),
            remote_start_hold=hold, placement_candidates=candidates,
            item=request.identity.item or records.MISSING_ITEM)
        self._take_pinned_permission(request)
        if self.lost_move_ids:
            place_key = _place_key(request.owner, request.since)
            place = self.places.get(place_key)
            if place is not None and place.episode == request.episode and isinstance(place.lost_launch_at, float):
                self._depart_queue_id(place.move_id)
                self.places[place_key] = replace(place, lost_launch_at=NoLostLaunch())
        self.current_assignments[request.episode] = key
        if destination.provider == "mac":
            self._record_mac_grant(assignment)
        return assignment

    def _record_mac_grant(self, assignment: placement.PlacementAssignment) -> None:
        """Save when the run asked for the Mac, when it got it, where, and which run (List 465)."""
        from scripts.mac_test.claim_state import RepositoryScope

        destination = assignment.destination
        scope = destination.scope
        path = self.state_dir / MAC_GRANTS_FILE
        try:
            self.writes.require(path)
            store.append_line(path, {
                "asked_at": store.utc_iso(assignment.since), "given_at": store.utc_iso(self.clock.now()),
                "destination": {"target": destination.target, "host": destination.host,
                                "scope": scope.name if isinstance(scope, RepositoryScope) else "whole Mac"},
                "run": {"episode": assignment.episode, "attempt": assignment.attempt, "host": assignment.owner.host,
                        "pid": assignment.owner.pid, "start_time": assignment.owner.start_time}})
        except OSError:
            store.note_error(f"mac grant record: {path}")

    def _aws_gate_spending(self, daily_limit: DailyLimitScope, *,
                           run: placement.SpendingRun = placement.SpendingRun.GATE
                           ) -> placement.AllowedHost | placement.TemporaryExclusion | None:
        """Give the spending answer for the current AWS grants, or None while the check for them runs.

        The check runs off the loop thread. An answer applies only to the grants that it read, so a new grant makes
        the next AWS gate wait for a new answer. A new check starts after each waiting pass.
        A run outside the daily limit gets the answer of its own scope.
        A Hana step that a limit refused asks again after each decline wait, and all such steps share the answer.
        """
        try:
            bindings = tuple(sorted((self._aws_gate_binding(self.assignments[key].assignment)
                for key in self.current_assignments.values()
                if self.assignments[key].assignment.destination.provider == "scaler"),
                key=lambda binding: binding.claim.claim_id))
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as error:
            return placement.TemporaryExclusion(f"AWS spending evidence is unavailable. {error}")
        now = self.clock.now()
        scope = type(daily_limit), run
        check = self.aws_spending_check.get(scope)
        if check is not None and check.eligibility.done():
            self.aws_spending[scope] = check
            del self.aws_spending_check[scope]
        answer = self.aws_spending.get(scope)
        if (run is placement.SpendingRun.HANA and answer is not None
                and now - answer.started_at < self._decline_wait_seconds()
                and isinstance(refused := answer.eligibility.result(), placement.TemporaryExclusion)):
            return refused
        if answer is not None and answer.bindings != bindings:
            answer = None
        if scope not in self.aws_spending_check and (
                answer is None or now - answer.started_at >= self._waiting_pass_interval()):
            check = SpendingAnswer(bindings, now,
                                   self.scaler_reader.spending(bindings, int(now), self._wake_loop, daily_limit, run))
            if check.eligibility.done():
                self.aws_spending[scope] = answer = check
            else:
                self.aws_spending_check[scope] = check
        if answer is None:
            return None
        # A spending answer lives as long as AWS availability evidence: one waiting pass and the AWS call limit.
        lifetime = self._waiting_pass_interval() + _aws_call_limit()
        if now - answer.started_at >= lifetime:
            return None
        eligibility = answer.eligibility.result()
        # A cost file changed during the check: a new check starts after one waiting pass, and later targets wait
        # for its answer up to the AWS call limit.
        return None if isinstance(eligibility, placement.EvidenceNeeded) else eligibility

    def _wake_loop(self) -> None:
        """Make a pass due from another thread."""
        try:
            os.eventfd_write(self.reading_events, 1)
        except OSError:
            pass

    def _aws_gate_binding(self, assignment: placement.PlacementAssignment) -> gate_dispatch.GateDispatchBinding:
        from scripts.aws_target import gate_dispatch

        claim = placement.assigned_claim_reference(assignment)
        directory, registry, account_settings = _provider_configuration().aws_gate_paths
        return gate_dispatch.GateDispatchBinding(claim, self._aws_gate_journal(assignment), directory, registry,
                                                 account_settings)

    def _aws_gate_journal(self, assignment: placement.PlacementAssignment) -> Path:
        return self.state_dir / f"aws-gate-{placement.assigned_claim_reference(assignment).claim_id}.json"

    def _require_enabled_scaler(self, request: wire.PlacementRequest, destination: placement.PlacementDestination,
                                registry: Path) -> None:
        from scripts.build_targets.gate_targets import configured_scaler_gate

        candidate = configured_scaler_gate(conf.read(registry), destination.target)
        if not isinstance(candidate.eligibility, placement.AllowedHost):
            reason = candidate.eligibility.reason
            if reason in ("off", placement.CLOUD_GATE_OFF_REASON):
                raise ScalerSwitchedOff("The AWS scaler is off" if reason == "off" else reason)
            raise ValueError(reason)
        if (candidate.destination, candidate.settings) != (destination, self._placement_settings(request, destination)):
            raise ValueError("The AWS scaler differs from the assigned target")

    def _publish_aws_gate_binding(self, request: wire.PlacementRequest,
                                  assignment: placement.PlacementAssignment) -> None:
        from scripts.aws_target import gate_dispatch

        local = request.local
        if not isinstance(local, wire.LocalAdmissionContext) or not local.sidecar:
            raise ValueError("The AWS gate placement has no sidecar")
        binding = self._aws_gate_binding(assignment)
        self._require_enabled_scaler(request, assignment.destination, binding.registry)
        path = gate_dispatch.gate_dispatch_binding_path(Path(local.sidecar))
        self.writes.require(path)
        binding.publish(path)

    def _placement_reply(self, request: wire.PlacementRequest, local_holder: placement.ResourceHolder,
                         keys: PlacementEvidenceKeys | None = None
                         ) -> wire.Assignment | wire.LocalPlacementGranted | wire.PlacementWait | wire.DispatchStatus | wire.Refused:
        # A competing replacement can take the place during this pass.
        if request.identity.replaces and (refusal := self._placement_refusal(request)) is not None:
            return refusal
        if (reason := self._reused_guest_timeout(request)) is not None:
            return wire.DispatchStatus(placement.UnknownAssignment(request.episode, ""),
                placement.ClosedAssignment(reason), placement.NoLaunchPermission(reason), reason, placement.DoNotRetry(reason))
        diagnostics = tuple(evidence.provider_diagnostic
            for candidate in self.placement_eligibility.get(request.episode, ())
            if candidate.destination.provider != "local" and isinstance(candidate.eligibility, placement.TemporaryExclusion)
            and candidate.eligibility.reason == "busy"
            if (key := self.placement_host_keys.get((request.episode, candidate.destination))) is not None
            for evidence in (self.host_evidence(key),)
            if isinstance(evidence, placement.FreshHostEvidence)
            and isinstance(evidence.provider_diagnostic, placement.BusyProviderDiagnostic))
        disk_exclusions = tuple(dict.fromkeys(candidate.destination.target
            for candidate in self.placement_eligibility.get(request.episode, ())
            if candidate.destination.provider == "mac"
            and isinstance(candidate.eligibility, (placement.FixedExclusion, placement.TemporaryExclusion))
            and candidate.eligibility.reason == "disk"))
        delayed: dict[str, placement.ProviderRetryNotice] = {}
        for attempt in self.assignments.values():
            report = attempt.terminal_report
            if (attempt.assignment.episode == request.episode and isinstance(attempt.state, placement.ClosedAssignment)
                    and isinstance(attempt.retry, placement.RetryAt) and attempt.retry.deadline > self.clock.now()
                    and isinstance(report, placement.TerminalAttemptReport)
                    and attempt.retry.deadline > report.received_at):
                target = attempt.assignment.destination.target
                delayed[target] = placement.ProviderRetryNotice(target, attempt.state.reason,
                    attempt.retry.deadline - report.received_at)
        retry_notices = tuple(delayed.values())
        stale_hana = (any(isinstance(candidate.eligibility, placement.FixedExclusion)
                          and candidate.eligibility.reason == placement.HANA_IMAGE_STALE
                          for candidate in self.placement_eligibility.get(request.episode, ()))
                      and not any(attempt.assignment.episode == request.episode
                                  and attempt.retry == placement.DoNotRetry(placement.HANA_IMAGE_STALE)
                                  for attempt in self.assignments.values()))
        owner = records.run_owner(request.owner.pid, request.owner.start_time)
        published = self.published
        position = published.wait_positions.get(owner, 0) if isinstance(published, PublishedReplies) else 0
        guest_waiting = False
        for key, guest in self.assignments.items():
            if guest.assignment.episode != request.episode or not is_mac_linux_guest(guest.assignment.destination):
                continue
            if _guest_retry_applies(guest, request):
                continue
            if _holds_consumed_guest_slot(guest):
                guest_waiting = True
                expired = self._expire_guest_replacement(guest)
                if expired is not guest:
                    self.assignments[key] = expired
                    self.persist()
                    self._schedule_pass()
                guest = expired
            report = guest.terminal_report
            if (guest.assignment.owner == request.owner and guest.assignment.since == request.since
                    and isinstance(guest.permission, placement.PermissionConsumed)
                    and isinstance(report, placement.TerminalAttemptReport)
                    and isinstance(report.outcome, placement.AttemptCancelled)):
                return self._placement_status(guest.assignment, report.outcome.reason, check_lifetime=False)
        if guest_waiting:
            return wire.PlacementWait(request.episode, request.since, position,
                self.placement_eligibility.get(request.episode, ()), provider_diagnostics=diagnostics,
                mac_disk_exclusions=disk_exclusions, retry_notices=retry_notices)
        saved = self.assignments.get(self.current_assignments.get(request.episode, ""))
        if saved is not None:
            report = saved.terminal_report
            if (isinstance(report, placement.TerminalAttemptReport)
                    and isinstance(report.outcome, placement.AttemptCancelled)
                    and (saved.aws_refusal != "none" or _final_mac_busy(saved.assignment.destination, report.outcome))):
                return self._placement_status(saved.assignment, report.outcome.reason, check_lifetime=False)
            state = self._assignment_state(saved, keys)
            if isinstance(state, placement.ClosedAssignment) and saved.assignment.destination.provider == "local":
                return self._placement_status(saved.assignment, state.reason)
            if isinstance(state, placement.ClosedAssignment):
                # A released provider claim is final only after a pass settles the attempt and its retry.
                self._schedule_pass()
                return wire.PlacementWait(request.episode, request.since, position,
                    self.placement_eligibility.get(request.episode, ()),
                    provider_diagnostics=diagnostics, mac_disk_exclusions=disk_exclusions,
                    retry_notices=retry_notices)
            if saved.assignment.destination.provider == "local":
                replay = self.ledger[request.episode]
                assert isinstance(replay.reply, wire.Admitted)
                return wire.LocalPlacementGranted(saved.assignment, replay.reply, diagnostics, disk_exclusions, stale_hana,
                                                  item=saved.item or request.identity.item)
            if (isinstance(saved.permission, placement.PermissionConsumed)
                    or saved.assignment.destination.provider == "scaler"
                    and isinstance(saved.terminal_report, placement.TerminalAttemptReport)):
                return wire.PlacementWait(request.episode, request.since, position,
                    self.placement_eligibility.get(request.episode, ()),
                    provider_diagnostics=diagnostics, mac_disk_exclusions=disk_exclusions,
                    retry_notices=retry_notices)
            destination = saved.assignment.destination
            hold, holder = self._remote_target_hold(destination, request.constraints.session, request.owner)
            if not isinstance(hold, placement.AllowedHost):
                if (isinstance(saved.terminal_report, placement.NoTerminalReport)
                        and (destination.provider == "mac" or is_mac_linux_guest(destination))):
                    # Release the lane for a kept run. A closed attempt cannot consume permission.
                    self._close_placement(saved, hold.reason, placement.RetryAt(0))
                wait = (wire.PlacementResourceWait(destination.target, hold.reason, holder)
                        if isinstance(hold, placement.TemporaryExclusion) else wire.PlacementEvidenceWait())
                return wire.PlacementWait(request.episode, request.since, position,
                    (placement.CandidateEligibility(destination, hold),), wait, diagnostics, disk_exclusions, retry_notices)
            if destination.provider == "scaler":
                try:
                    self._publish_aws_gate_binding(request, saved.assignment)
                except (OSError, ValueError) as error:
                    if isinstance(error, ScalerSwitchedOff) and uses_automatic_gate_targets(request):
                        reason = placement.CLOUD_GATE_OFF_REASON
                        report = placement.TerminalAttemptReport(placement.PrelaunchRefused(reason, "aws_closed"),
                            placement.DispatchPathPending(reason), self.clock.now())
                        saved = replace(saved, terminal_report=report, retry=placement.RetryAt(0))
                        self.assignments[execution_identity.attempt_key(saved.assignment.episode, saved.assignment.attempt)] = saved
                        if not self._settle_aws_dispatch(saved):
                            self.persist()
                        reading = tuple(replace(candidate, eligibility=placement.TemporaryExclusion(reason))
                            if candidate.destination == saved.assignment.destination else candidate
                            for candidate in self._placement_candidate_reading(request))
                        return wire.PlacementWait(request.episode, request.since, position, reading)
                    reason = f"The AWS placement binding is unavailable. {error}"
                    self._close_placement(saved, "cancelled", placement.DoNotRetry(reason))
                    return self._placement_status(saved.assignment, reason, check_lifetime=False)
            if (is_mac_linux_guest(saved.assignment.destination)
                    and isinstance(setup := self.mac_linux_state, MacLinuxStateUnavailable)):
                return wire.Refused(setup.reason)
            return wire.Assignment(saved.assignment, diagnostics, disk_exclusions, stale_hana,
                                   item=saved.item or request.identity.item)
        terminal = [saved for saved in self.assignments.values() if isinstance(saved.state, placement.ClosedAssignment)
                    and saved.state.reason in ("completed", "cancelled")
                    and _placement_history_applies(saved, request)]
        if terminal:
            saved = terminal[-1]
            return self._placement_status(saved.assignment,
                saved.retry.reason if isinstance(saved.retry, placement.DoNotRetry) else "")
        candidates = self.placement_eligibility.get(request.episode, ())
        selection = request.constraints.selection
        region = request.constraints.hana_gpu_region

        def waits_for_hana_gpu_region(candidate: placement.CandidateEligibility) -> bool:
            return (isinstance(region, Pinned) and is_hana_gpu_destination(candidate.destination)
                    and candidate.eligibility == placement.TemporaryExclusion(hana_gpu_region_busy_reason(region)))

        if isinstance(selection, placement.MacOnlyHost):
            refusal = next((candidate.eligibility.reason for candidate in candidates
                if candidate.destination.target == "mac"
                and isinstance(candidate.eligibility, (placement.FixedExclusion, placement.TemporaryExclusion))
                and candidate.eligibility.reason not in ("busy", placement.MAC_OUTAGE_WAIT, placement.TARGET_HELD)
                and not _waits_for_mac_berth(candidate.eligibility.reason)
                and not candidate.eligibility.reason.startswith(placement.LANE_CLOSED)), "")
            if refusal:
                return wire.DispatchStatus(placement.UnknownAssignment(request.episode, ""),
                    placement.ClosedAssignment(refusal), placement.NoLaunchPermission(refusal),
                    refusal, placement.DoNotRetry(refusal))
        if isinstance(selection, placement.PinnedHost):
            selected = tuple(candidate for candidate in candidates if candidate.destination.target == selection.target)
            if selected and all(isinstance(candidate.eligibility, (placement.FixedExclusion, placement.TemporaryExclusion))
                    and not (isinstance(candidate.eligibility, placement.TemporaryExclusion)
                             and (candidate.eligibility.reason.startswith(placement.LANE_CLOSED)
                                  or _waits_for_mac_berth(candidate.eligibility.reason)))
                    and not waits_for_hana_gpu_region(candidate)
                    and isinstance(placement.retry_decision(candidate.destination, candidate.eligibility.reason, self.clock.now(),
                                                            self._decline_wait_seconds(), pinned_host=True),
                        placement.DoNotRetry) for candidate in selected):
                reason = "; ".join(candidate.eligibility.reason for candidate in selected
                    if isinstance(candidate.eligibility, (placement.FixedExclusion, placement.TemporaryExclusion)))
                return wire.DispatchStatus(placement.UnknownAssignment(request.episode, ""), placement.ClosedAssignment(reason),
                    placement.NoLaunchPermission(reason), reason, placement.DoNotRetry(reason))
        if candidates and all(isinstance(candidate.eligibility, placement.FixedExclusion) for candidate in candidates):
            reason = "; ".join(candidate.eligibility.reason for candidate in candidates
                if isinstance(candidate.eligibility, placement.FixedExclusion))
            return wire.DispatchStatus(placement.UnknownAssignment(request.episode, ""), placement.ClosedAssignment(reason),
                placement.NoLaunchPermission(reason), reason, placement.DoNotRetry(reason))
        reading = self._with_placement_candidate_waits(request.episode, candidates)
        waiting = self.waiters.get(request.episode)
        wait = waiting.last_reply if waiting is not None else NO_WAIT_REPLY
        available_candidates = candidates
        if isinstance(wait, wire.Wait):
            if wait.position != position:
                wait = replace(wait, position=position)
            reason = wait.reason
            cause = reason.cause if isinstance(reason, records.HeadAdmissionStatus) else reason
            if isinstance(cause, placement.CargoFolderWait | records.BuildSpaceHold | records.EstimateExpired):
                return wire.PlacementWait(request.episode, request.since, position, reading,
                    wait, diagnostics, disk_exclusions, retry_notices)
            if isinstance(cause, records.RunLimitWait):
                available_candidates = tuple(candidate for candidate in candidates
                    if candidate.destination.host != cause.machine)
        blocked = [candidate for candidate in available_candidates
            if isinstance(candidate.eligibility, placement.TemporaryExclusion)
            and (candidate.eligibility.reason in ("blocked", "busy", "starting", placement.MAC_OUTAGE_WAIT, placement.TARGET_HELD,
                                                  placement.HANA_GPU_RUN_LIMIT_WAIT)
                 or waits_for_hana_gpu_region(candidate))]
        usable = [candidate for candidate in candidates if not isinstance(candidate.eligibility, placement.FixedExclusion)]
        if (len(usable) == 1 and isinstance(only := usable[0].eligibility, placement.TemporaryExclusion)
                and placement.machine_wait_text(usable[0].destination.target, only.reason)):
            # The step has no second machine, so the reply names the Mac also while it is absent.
            blocked = usable
        if owner in self.placement_run_limited and any(item.destination.provider == "mac" for item in blocked):
            available_candidates = tuple(candidate for candidate in available_candidates
                if candidate.destination.provider != "local"
                or not isinstance(candidate.eligibility, placement.EvidenceNeeded))
        if any(isinstance(candidate.eligibility, placement.EvidenceNeeded) for candidate in available_candidates):
            return wire.PlacementWait(request.episode, request.since, position, reading,
                provider_diagnostics=diagnostics, mac_disk_exclusions=disk_exclusions, retry_notices=retry_notices)
        blocked.sort(key=lambda candidate: candidate.destination.provider != "local")
        local_possible = any(candidate.destination.provider == "local"
            and isinstance(candidate.eligibility, (placement.AllowedHost, placement.EvidenceNeeded))
            for candidate in available_candidates)
        if blocked and (blocked[0].destination.provider == "local" or not local_possible):
            candidate = blocked[0]
            if candidate.destination.provider == "local":
                holder = local_holder
            else:
                # Name the holder from the reading that made this candidate wait, never a newer one.
                holder = self.provider_hold_holders.get(request.episode, {}).get(
                    candidate.destination, placement.ResourceHolderUnknown())
            assert isinstance(candidate.eligibility, placement.TemporaryExclusion)
            aws = (self._aws_gate_refusal(request.episode, request.identity.gate_targets,
                                         published.providers, published.cloud_slots_used)
                   if candidate.destination.provider == "local" and isinstance(published, PublishedReplies)
                   else records.NoAwsGateRefusal())
            return wire.PlacementWait(request.episode, request.since, position, reading,
                wire.PlacementResourceWait(candidate.destination.target, candidate.eligibility.reason, holder,
                                           aws_gate_refusal=aws), diagnostics, disk_exclusions, retry_notices)
        if isinstance(wait, wire.Wait):
            return wire.PlacementWait(request.episode, request.since, position,
                reading, wait, diagnostics, disk_exclusions, retry_notices)
        return wire.PlacementWait(request.episode, request.since, position, reading,
            provider_diagnostics=diagnostics, mac_disk_exclusions=disk_exclusions, retry_notices=retry_notices)

    def _cargo_folder_holders(self) -> dict[str, tuple[str, ...]]:
        """Name the session and step of each local step that holds a Cargo folder (List 2862)."""
        holders: dict[str, tuple[str, ...]] = {}
        for record in self.reservations.values():
            if isinstance(record.place, wire.LocalPlace) and isinstance(record.cargo_folder, placement.CargoFolder):
                path = str(record.cargo_folder.path)
                holders[path] = (*holders.get(path, ()), gate.reservation_holder_name(reservation_row(record)))
        return holders

    def _occupied_local_cargo_folders(self) -> frozenset[placement.CargoFolder]:
        """Keep each local folder occupied until its reservation ends."""
        # Automatic cleanup waits for owner exit and an empty or absent scope.
        # ReleaseRequest and TokenWaitRequest skip the scope check. The caller must stop Cargo first.
        # Verify drains the scope before a normal release.
        return frozenset(record.cargo_folder for record in self.reservations.values()
                         if isinstance(record.place, wire.LocalPlace)
                         and isinstance(record.cargo_folder, placement.CargoFolder))

    def _placement_candidate_reading(self, request: wire.PlacementRequest) -> tuple[placement.CandidateEligibility, ...]:
        """Keep the named destinations in order and give their plain reasons."""
        candidates = self.placement_eligibility.get(request.episode)
        if candidates is None:
            candidates = tuple(placement.CandidateEligibility(candidate.destination,
                placement.EvidenceNeeded(placement.TARGET_READING_UNAVAILABLE)
                    if isinstance(candidate.eligibility, placement.AllowedHost) else candidate.eligibility)
                for candidate in request.constraints.candidates)
        return tuple(replace(candidate, eligibility=replace(state, reason=reason))
                     if not isinstance(state := candidate.eligibility, placement.AllowedHost)
                     and (reason := placement.PLACEMENT_REASON_TEXT.get(state.reason)) is not None else candidate
                     for candidate in candidates)

    def _with_placement_candidate_waits(self, episode: str, candidates: tuple[placement.CandidateEligibility, ...],
                                        *, for_queue_row: bool = False
                                       ) -> tuple[placement.CandidateEligibility, ...]:
        """Publish pass reasons and check that each assignment still holds its place."""
        waits = self.placement_candidate_waits.get(episode)
        if not waits:
            return self._with_permission_without_place(
                episode, tuple(self._with_lost_mac_claim(candidate) for candidate in candidates))
        reading: list[placement.CandidateEligibility] = []
        for candidate in candidates:
            wait = waits.get(candidate.destination)
            reason = None
            if isinstance(wait, PlacementPassWait):
                if for_queue_row or not wait.row_only:
                    reason = wait.reason
            elif isinstance(wait, PlacementAssignmentWait):
                assignment = wait.assignment
                key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
                saved = self.assignments.get(key)
                if (self.current_assignments.get(assignment.episode) == key
                        and saved is not None and isinstance(saved.state, placement.CurrentAssignment)):
                    reason = (self._mac_assignment_wait_reason(saved) if assignment.destination.provider == "mac"
                              else placement.PLACEMENT_REASON_TEXT["busy"])
            reading.append(replace(candidate, eligibility=placement.TemporaryExclusion(reason))
                           if reason is not None else candidate)
        return self._with_permission_without_place(
            episode, tuple(self._with_lost_mac_claim(candidate) for candidate in reading))

    def _with_permission_without_place(self, episode: str, candidates: tuple[placement.CandidateEligibility, ...]
                                       ) -> tuple[placement.CandidateEligibility, ...]:
        """Give the Mac the reason that the run's Mac permission has no effect, while the lane is missing or 0 (List 6427).

        This changes only the published reading. The placement decision does not read it.
        """
        permission = next((permission for permission in self.machine_permissions.values()
                           if episode in permission.without_place), None)
        request = self.placement_requests.get(episode)
        if not candidates or permission is None or request is None:
            return candidates
        pinned = named_machines.pinned_request(self.permitted_candidates(request, permission), permission)
        if isinstance(pinned, wire.Refused) or not self._repository_without_mac_lane(pinned):
            return candidates
        mac = pinned.constraints.candidates[0].destination
        return (*(candidate for candidate in candidates if candidate.destination.target != mac.target),
                placement.CandidateEligibility(mac, placement.FixedExclusion(placement.MAC_PERMISSION_WITHOUT_PLACE)))

    @staticmethod
    def _with_lost_mac_claim(candidate: placement.CandidateEligibility) -> placement.CandidateEligibility:
        """Name the lost run that holds the Mac and why its claim stays, in place of a busy reason."""
        state = candidate.eligibility
        if (candidate.destination.provider != "mac" or not isinstance(state, placement.TemporaryExclusion)
                or not (placement.candidate_reason_words(state.reason) == placement.PLACEMENT_REASON_TEXT["busy"]
                        or state.reason.startswith(placement.MAC_ASSIGNMENT_HOLD_PREFIX))):
            return candidate
        reason = _provider_configuration().lost_mac_claim_wait(candidate.destination)
        return replace(candidate, eligibility=placement.TemporaryExclusion(reason)) if reason else candidate

    def _newer_remote_free_readings(self, queued: list[wire.PlacementRequest]
                                   ) -> dict[tuple[str, placement.PlacementDestination], float]:
        """Find newer free readings for higher busy steps at the same Mac destination."""
        free: dict[placement.PlacementDestination, float] = {}
        shared: dict[tuple[str, placement.PlacementDestination], float] = {}
        busy = placement.TemporaryExclusion("busy")
        for request in reversed(queued):
            allowed: list[placement.FreshHostEvidence] = []
            for candidate in self.placement_eligibility.get(request.episode, ()):
                destination = candidate.destination
                if (destination.provider != "mac"
                        or not (candidate.eligibility == busy or isinstance(candidate.eligibility, placement.AllowedHost))):
                    continue
                pair = (request.episode, destination)
                key = self.placement_host_keys.get(pair)
                evidence = self.host_evidence(key) if key is not None else None
                if not isinstance(evidence, placement.FreshHostEvidence):
                    continue
                if isinstance(candidate.eligibility, placement.AllowedHost):
                    if isinstance(evidence.eligibility, placement.AllowedHost):
                        allowed.append(evidence)
                    continue
                # Share a free reading only for busy eligibility at the same destination.
                # Each step keeps its session block, copy give-way, disk floor, and support checks.
                if not (evidence.eligibility == busy or isinstance(evidence.eligibility, placement.AllowedHost)):
                    continue
                latest = free.get(destination, evidence.observed_at)
                if latest > evidence.observed_at:
                    shared[pair] = latest
            for evidence in allowed:
                destination = evidence.key.destination
                free[destination] = max(free.get(destination, evidence.observed_at), evidence.observed_at)
        return shared

    def _placement_choices(self, request: wire.PlacementRequest) -> tuple[placement.CandidateEligibility, ...]:
        """Use the full registry order for an automatic gate."""
        candidates = self.placement_eligibility.get(request.episode, ())
        if uses_automatic_gate_targets(request):
            return candidates
        # Other placements keep the guest's existing chance to answer before the local fallback.
        for index, candidate in enumerate(candidates):
            if is_mac_linux_guest(candidate.destination) and isinstance(candidate.eligibility, placement.EvidenceNeeded):
                return candidates[:index + 1]
        return candidates

    def _placement_preview_inputs(self, inputs: records.QueueInputs, owners: dict[str, wire.PlacementRequest],
                                  choices: dict[str, tuple[placement.CandidateEligibility, ...]]
                                  ) -> tuple[records.QueueInputs, set[str]]:
        """Prepare the local order before the placement walk."""
        preview_ordered: list[tuple[Path, records.Waiter]] = []
        deferred_local: set[str] = set()
        for path, row in inputs.ordered:
            owner = records.waiter_owner(row)
            request = owners.get(owner)
            if request is not None:
                if not any(candidate.destination.provider == "local" for candidate in choices[owner]):
                    deferred_local.add(owner)
                prerequisite = self.prerequisites.get(request.episode)
                if (isinstance(prerequisite, placement.TokenRequired)
                        and isinstance(prerequisite.readiness, placement.TokenReadinessUnchecked)):
                    row = row.copy()
                    _ = row.pop("token_left_at", None)
                    _ = row.pop("token_back_at", None)
            preview_ordered.append((path, row))
        return without_owners(replace(inputs, ordered=preview_ordered), deferred_local), deferred_local

    def _placement_pass(self, inputs: records.QueueInputs, full_order: list[tuple[Path, records.RankedWaiter]],
                        configuration: gate.UsableAdmissionConfiguration, keys: PlacementEvidenceKeys,
                        mac_busy_refusals: Mapping[str, float], cloud_grants: Mapping[str, list[WaitingAdmission]],
                        slots_used: int
                        ) -> tuple[records.QueueInputs, set[str], int]:
        """Settle remote grants before the final local plan. Keep pending remote starts until their holds end."""
        from scripts.mac_test import mac_test

        policy = configuration.config.policy
        ordered = self._visible_queue_order(full_order)
        visible_ids = {row.get("move_id", "") for _, row in ordered}
        owners = {records.waiter_owner(self._placement_row(request)): request
                  for request in self.placement_requests.values() if self._placement_waiting(request)}
        if not owners and not cloud_grants:
            self.placement_holds = {}
            self.placement_hold_answers = {}
            return inputs, set(), slots_used
        queued = [request for _, row in ordered if (request := owners.get(records.waiter_owner(row))) is not None]
        for request in queued:
            self._use_finished_mac_probe(request, keys, mac_busy_refusals, slots_used)
        shared_free_at = self._newer_remote_free_readings(queued)
        local_occupied = inputs.occupied_cargo_folders

        def preview_local(current: records.QueueInputs, choices: dict[str, tuple[placement.CandidateEligibility, ...]]
                          ) -> LocalPlacementPreview:
            preview_inputs, deferred = self._placement_preview_inputs(current, owners, choices)
            starts: set[str] = set()
            waits: dict[str, records.WaitReason] = {}
            self.placement_run_limited.clear()
            if preview_inputs.ordered:
                with_returns, _ = with_guest_claim_returns(preview_inputs, ordered, deferred, policy)
                result = gate.admission_pass(with_returns, with_returns.now, policy)
                starts = {row.owner for row in result.rows if isinstance(row.admission, gate.ProposedAdmission)}
                waits = {row.owner: row.reason for row in result.rows if isinstance(row.admission, gate.NotAdmitted)}
                self.placement_run_limited.update(
                    row.owner for row in result.rows if isinstance(row.decision.run_limit, records.RunLimitWait))
            return LocalPlacementPreview(inputs=preview_inputs, deferred_owners=deferred,
                                         starting_owners=starts, waits=waits)

        choices: dict[str, tuple[placement.CandidateEligibility, ...]] = {
            owner: self._placement_choices(request) for owner, request in owners.items()}
        preview = preview_local(inputs, choices)
        copies = tuple(request for request in owners.values() if isinstance(request.purpose, placement.SpeculativeCopy))
        held_copies = [saved.assignment
            for episode, key in self.current_assignments.items()
            if (saved := self.assignments.get(key)) is not None
            and isinstance(saved.state, placement.CurrentAssignment)
            and (submitted := self.placement_requests.get(episode)) is not None
            and isinstance(submitted.purpose, placement.SpeculativeCopy)]
        open_mac_assignments = [saved
            for key in self.current_assignments.values()
            if (saved := self.assignments.get(key)) is not None
            and saved.assignment.destination.provider == "mac"
            and isinstance(self._assignment_state(saved, keys), placement.CurrentAssignment)]
        copies_signalled: set[tuple[int, str]] = set()

        def mac_wait_and_request_copy_stop(destination: placement.PlacementDestination,
                                           purpose: placement.PlacementPurpose
                                           ) -> PlacementCandidateWait | placement.AllowedHost:
            wait = self._mac_lane_wait(destination, purpose, keys, open_mac_assignments)
            if not isinstance(wait, MacCopyStopNeeded):
                return wait
            for claim in wait.copies:
                owner = claim.record["pid"], claim.record["proc_start"]
                if owner not in copies_signalled:
                    copies_signalled.add(owner)
                    mac_test.stop_copy(claim.record)
            return wait.wait

        cargo_grants = {placement.assigned_claim_reference(saved.assignment).claim_id
                        for saved in self.assignments.values() if isinstance(saved.state, placement.CurrentAssignment)
                        and saved.assignment.destination.target == "cargo-aws"}
        gpu_grants: dict[str, PinValue] = {}
        hana_cpu_grants: set[str] = set()
        for episode, attempt_key in self.current_assignments.items():
            saved = self.assignments.get(attempt_key)
            if (saved is not None and isinstance(saved.state, placement.CurrentAssignment)
                    and is_hana_gpu_destination(saved.assignment.destination)):
                submitted = self.placement_requests.get(episode)
                claim_id = placement.assigned_claim_reference(saved.assignment).claim_id
                gpu_grants[claim_id] = submitted.constraints.hana_gpu_region if submitted is not None else UNPINNED
                if submitted is not None and hana_cpu_request(submitted):
                    hana_cpu_grants.add(claim_id)
        removed: set[str] = set()
        pending_remote_starts = set(inputs.pending_remote_starts)
        cargo_folders = dict(inputs.cargo_folders)
        held: list[PlacementHold] = []
        held_mac_busy: dict[placement.PlacementDestination, list[MacBusyHold]] = {}
        taken: list[placement.PlacementAssignment] = []
        holds: dict[tuple[str, placement.PlacementDestination], float] = {}
        answers: dict[tuple[str, placement.PlacementDestination], float] = {}
        preview_stale = False

        def refresh_local_preview() -> None:
            nonlocal inputs, choices, preview, preview_stale
            inputs = replace(inputs, pending_remote_starts=frozenset(pending_remote_starts),
                             cargo_folders=cargo_folders, slots=tuple(self.slots.values()))
            choices = {owner: self._placement_choices(request) for owner, request in owners.items()
                       if owner not in removed}
            preview = preview_local(without_owners(inputs, removed), choices)
            preview_stale = False

        direct_blocked = False
        for _, row in full_order:
            row_id = row.get("move_id", "")
            if row_id.startswith((CLOUD_REQUEST_ROW, CLOUD_GROUP_ROW)):
                members = cloud_grants.get(row_id)
                if members is not None and not direct_blocked:
                    if slots_used + len(members) > configuration.cloud_gate_lane_count:
                        direct_blocked = True
                    else:
                        self._admit(members, configuration.config, configuration.peak_history_share_percent,
                                    cargo_folder=placement.NoCargoFolder(), verify_slots={},
                                    slots_used=slots_used)
                        slots_used += len(members)
                        preview_stale = True
                continue
            if row_id not in visible_ids:
                continue
            owner = records.waiter_owner(row)
            request = owners.get(owner)
            if request is None:
                continue
            if preview_stale:
                refresh_local_preview()
            candidate_waits: dict[placement.PlacementDestination, PlacementCandidateWait] = {}
            candidates = self.placement_eligibility.get(request.episode, ())
            considered = choices[owner]
            if considered and len(considered) < len(candidates):
                preferred = considered[-1].destination.target
                for candidate in candidates[len(considered):]:
                    if isinstance(candidate.eligibility, placement.AllowedHost):
                        # The caller still needs the local candidate's eligibility in PlacementWait.
                        candidate_waits[candidate.destination] = PlacementPassWait(
                            f"waiting for the {preferred} answer", row_only=candidate.destination.provider == "local")
            # Save the local preview before a remote grant can end the search.
            if (request.identity.gate_targets is not None and owner in preview.waits
                    and (reason := records.reason_phrase(preview.waits[owner], ()))):
                for candidate in considered:
                    if (candidate.destination.provider == "local"
                            and isinstance(candidate.eligibility, placement.AllowedHost)):
                        candidate_waits[candidate.destination] = PlacementPassWait(reason)
            prerequisite = self.prerequisites.get(request.episode)
            initial_readiness_unchecked = (isinstance(prerequisite, placement.TokenRequired)
                and isinstance(prerequisite.readiness, placement.TokenReadinessUnchecked))
            waiting_for: list[PlacementHold] = []
            waiting_for_mac_busy: list[MacBusyHold] = []
            record_alternatives = request.identity.gate_targets is not None

            def ready_destinations(request: wire.PlacementRequest) -> Generator[placement.PlacementDestination]:
                for index, candidate in enumerate(considered):
                    destination = candidate.destination
                    if destination.provider == "local" and (
                            owner in self.placement_run_limited or request.constraints.cargo_folder in local_occupied):
                        continue
                    if (initial_readiness_unchecked and destination.provider == "local"
                            and isinstance(inputs.build_space, records.NoBuildSpaceHold)
                            and isinstance(candidate.eligibility, placement.EvidenceNeeded)
                            and not uses_automatic_gate_targets(request)):
                        for later in considered[index + 1:]:
                            if later.destination.provider != "local" and isinstance(later.eligibility, placement.AllowedHost):
                                candidate_waits[later.destination] = PlacementPassWait("waiting for the natedev reading")
                        break
                    shared_at = shared_free_at.get((request.episode, destination))
                    if shared_at is None and not isinstance(candidate.eligibility, placement.AllowedHost):
                        if (open_mac_assignments and destination.provider == "mac"
                                and isinstance(request.purpose, placement.NormalStep)
                                and candidate.eligibility == placement.TemporaryExclusion("busy")):
                            # Ask a copy to stop even when its claim made the probe report busy.
                            _ = mac_wait_and_request_copy_stop(destination, request.purpose)
                        hold = self._placement_hold(request, candidate, answers)
                        if hold is not None:
                            waiting_for.append(hold)
                        mac_busy_hold = self._mac_busy_hold(request, candidate)
                        if mac_busy_hold is not None:
                            waiting_for_mac_busy.append(mac_busy_hold)
                        continue
                    if isinstance(request.purpose, placement.SpeculativeCopy):
                        copy_holder = next((saved for saved in held_copies if saved.destination == destination), None)
                        if copy_holder is not None:
                            candidate_waits[destination] = PlacementAssignmentWait(copy_holder)
                            continue
                        competing = [copy for copy in copies if any(
                            choice.destination == destination and (isinstance(choice.eligibility, placement.AllowedHost)
                                or (copy.episode, destination) in shared_free_at)
                            for choice in self.placement_eligibility.get(copy.episode, ()))]
                        newest = max(competing, key=lambda copy: placement.copy_order(
                            cast(placement.SpeculativeCopy, copy.purpose), copy.episode))
                        if newest.episode != request.episode:
                            candidate_waits[destination] = PlacementPassWait("a newer copy has priority")
                            continue
                    if destination.provider == "local":
                        if owner in preview.starting_owners:
                            yield destination
                        continue
                    if destination.provider == "scaler":
                        spending = (CLOUD_SLOTS_FULL if self._cloud_slots_full(slots_used)
                                    else self._aws_gate_spending(command_daily_limit(request.constraints.command)))
                        if spending is None:
                            # The check for the current AWS grants runs; its answer wakes the loop.
                            candidate_waits[destination] = PlacementPassWait(placement.AWS_SPENDING_CHECK_WAIT)
                            continue
                        if isinstance(spending, placement.TemporaryExclusion):
                            self.placement_eligibility[request.episode] = tuple(
                                replace(item, eligibility=spending) if item.destination == destination else item
                                for item in self.placement_eligibility[request.episode])
                            continue
                    else:
                        earlier_grant = next((other for other in taken
                                              if same_remote_resource(other.destination, destination)), None)
                        if earlier_grant is not None:
                            candidate_waits[destination] = PlacementAssignmentWait(earlier_grant)
                            continue
                        mac_busy_holds = held_mac_busy.get(destination)
                        busy = False
                        if held or mac_busy_holds:
                            key = self.placement_host_keys.get((request.episode, destination))
                            observed_at = (shared_at if shared_at is not None else
                                self.host_evidence(key).observed_at if key is not None else self.clock.now())
                            # Keep the shared hold starts for later candidates with overlapping scopes.
                            held_for_older = self._held_for_older(destination, observed_at, held, holds)
                            if mac_busy_holds and isinstance(request.purpose, placement.NormalStep):
                                has_other_hold = held_for_older and self._held_for_other_reason(
                                    destination, observed_at, held, holds, mac_busy_holds)
                                if not has_other_hold:
                                    busy = held_for_older = self._held_for_mac_busy(
                                        observed_at, mac_busy_holds, expedite=not held_for_older)
                            if held_for_older:
                                candidate_waits[destination] = PlacementPassWait(
                                    placement.PLACEMENT_REASON_TEXT["busy"] if busy else "waiting for an earlier request")
                                continue
                    mac = destination.provider == "mac"
                    if mac:
                        wait = mac_wait_and_request_copy_stop(destination, request.purpose)
                        if not isinstance(wait, placement.AllowedHost):
                            candidate_waits[destination] = wait
                            continue
                    if destination.target == "cargo-aws":
                        from scripts.aws_target.cargo_placement import cargo_slots

                        cargo_evidence = self._request_host_evidence(request, destination)
                        if not isinstance(cargo_evidence, placement.FreshHostEvidence):
                            continue
                        occupied = cargo_grants | {c.reference.claim_id for c in
                                                   (*cargo_evidence.claims, *cargo_evidence.cleanup_claims)}
                        if len(occupied) >= cargo_slots(_provider_configuration().read("build_targets")):
                            candidate_waits[destination] = PlacementPassWait("The Cargo lane is full")
                            continue
                    hana_gpu = is_hana_gpu_destination(destination)
                    hana_cpu = hana_gpu and hana_cpu_request(request)
                    if hana_gpu:
                        gpu_key = self.placement_host_keys.get((request.episode, destination))
                        evidence = (self.host_evidence(gpu_key) if gpu_key is not None else
                            placement.EvidenceNeeded(placement.TARGET_READING_UNAVAILABLE))
                        slots = self.configuration.hana_gpu_lane_count if isinstance(
                            self.configuration, gate.UsableAdmissionConfiguration) else 0
                        try:
                            test_slots = (None if hana_cpu else target_config.lane_count(target_config.lane_limit(
                                _provider_configuration().read('build_targets'), 'hana-gpu', 'hana', gpu_tests=True,
                                required=True)))
                        except conf.Unusable as error:
                            capacity = placement.FixedExclusion(str(error))
                        else:
                            capacity = hana_gpu_capacity(request.constraints.hana_gpu_region, gpu_grants, slots, evidence,
                                earlier_grant_ids=self._earlier_hana_gpu_grant_ids(request, evidence), test_slots=test_slots,
                                cpu_grants=hana_cpu_grants)
                        if not isinstance(capacity, placement.AllowedHost):
                            self.placement_eligibility[request.episode] = tuple(
                                replace(item, eligibility=capacity) if item.destination == destination else item
                                for item in self.placement_eligibility[request.episode])
                            continue
                    if record_alternatives and mac:
                        with self.mac_recovery_lock:
                            if self._placement_mac_excluded(request, destination):
                                continue
                    yield destination

            ready = ready_destinations(request)
            # Record all gate candidates before the first grant changes the available resources.
            for destination in tuple(ready) if record_alternatives else ready:
                if destination.provider == "local":
                    break
                mac = destination.provider == "mac"
                hana_gpu = is_hana_gpu_destination(destination)
                hana_cpu = hana_gpu and hana_cpu_request(request)
                with self.mac_recovery_lock if mac else nullcontext():
                    # A sweep can start after the eligibility check.
                    if mac and self._placement_mac_excluded(request, destination):
                        continue
                    if candidate_waits:
                        self.placement_candidate_waits[request.episode] = candidate_waits
                    assignment = self._new_assignment(request, destination, configuration.remote_start_hold_seconds)
                if hana_gpu:
                    claim_id = placement.assigned_claim_reference(assignment).claim_id
                    gpu_grants[claim_id] = request.constraints.hana_gpu_region
                    if hana_cpu:
                        hana_cpu_grants.add(claim_id)
                if destination.target == "cargo-aws":
                    cargo_grants.add(placement.assigned_claim_reference(assignment).claim_id)
                taken.append(assignment)
                if isinstance(request.purpose, placement.SpeculativeCopy):
                    held_copies.append(assignment)
                saved = self.assignments[execution_identity.attempt_key(assignment.episode, assignment.attempt)]
                if isinstance(saved.remote_start_hold, records.RemoteStartHold):
                    if self._local_placement_eligibility(request) != placement.TemporaryExclusion("blocked"):
                        pending_remote_starts.add(owner)
                        folder = request.constraints.cargo_folder
                        if isinstance(folder, placement.CargoFolder):
                            cargo_folders[owner] = folder
                else:
                    self._remove_waiter(self.waiters.get(request.episode))
                    if isinstance(request.purpose, placement.NormalStep):
                        self._release_unclaimed_remote_slots(request)
                    removed.add(owner)
                if destination.provider == "scaler":
                    slots_used += 1
                    preview_stale = True
                break
            else:
                for mac_busy_hold in waiting_for_mac_busy:
                    held_mac_busy.setdefault(mac_busy_hold.key.destination, []).append(mac_busy_hold)
                for hold in waiting_for:
                    held.append(hold)
                    start = self.placement_holds.get((hold.episode, hold.destination))
                    # A hold lasts until the next probe of the older request; it never starts again on the same reading.
                    if start is not None and hold.observed_at < start:
                        holds[(hold.episode, hold.destination)] = start
            if candidate_waits:
                self.placement_candidate_waits[request.episode] = candidate_waits
        if preview_stale:
            refresh_local_preview()
        self.placement_holds = holds
        self.placement_hold_answers = answers
        local_order = (preview.inputs.ordered_owners() | pending_remote_starts) - removed
        named = {owner: candidates for owner, request in owners.items()
                 if self._placement_waiting(request) and (candidates := self._placement_candidate_reading(request))}
        return replace(inputs, ordered=[(path, row) for path, row in ordered
            if records.waiter_owner(row) in local_order], slots=tuple(self.slots.values()), cargo_folders=cargo_folders,
            pending_remote_starts=frozenset(pending_remote_starts), placement_candidates=named), preview.deferred_owners, slots_used

    def _placement_mac_excluded(self, request: wire.PlacementRequest,
                                destination: placement.PlacementDestination) -> bool:
        key = self.placement_host_keys.get((request.episode, destination))
        switch_check = key.mac_switch_check if key is not None else target_config.MacSwitchCheck.BEFORE_CLAIM
        reason = self._mac_berth_hold(destination, switch_check, installer=key is not None and key.mac_berth_installer)
        if not reason:
            floor = self._mac_key_floor(key) if key is not None else None
            if not self._mac_disk_excluded(destination.host, floor):
                return False
            reason = "disk"
        self.placement_eligibility[request.episode] = tuple(
            replace(item, eligibility=placement.TemporaryExclusion(reason))
            if item.destination == destination else item for item in self.placement_eligibility[request.episode])
        return True

    def _mac_assignment_wait_reason(self, saved: records.SavedPlacementAssignment) -> str:
        """Name the run whose Mac assignment holds the candidate."""
        from scripts.mac_test.claim_state import RepositoryScope

        assignment = saved.assignment
        claim = (saved.provider if isinstance(saved.provider, placement.ProviderClaimReference)
                 else placement.assigned_claim_reference(assignment))
        session = assignment.session
        holder = session.session_id if isinstance(session, OwningSession) else f"PID {assignment.owner.pid}"
        run = f"{claim.scope.name} run" if isinstance(claim.scope, RepositoryScope) else "run"
        report = saved.terminal_report
        cleanup = (not self._placement_owner_live(assignment.owner)
                   or isinstance(report, placement.TerminalAttemptReport)
                   and isinstance(report.path, placement.DispatchPathPending))
        return f"{placement.MAC_ASSIGNMENT_HOLD_PREFIX}{holder} {run}" + (" (cleanup)" if cleanup else "")

    def _earlier_hana_gpu_grant_ids(self, request: wire.PlacementRequest,
                                   evidence: placement.HostEvidence | placement.EvidenceNeeded) -> frozenset[str]:
        """Find earlier grants in the same live Verify call after a new provider reading."""
        received_at = self.placement_received_at.get(request.episode)
        if not (received_at is not None and isinstance(evidence, placement.FreshHostEvidence)
                and evidence.observed_at > received_at):
            return frozenset()
        run, verify = request.run, request.identity.verify
        if not (isinstance(run, wire.RunIdentity) and isinstance(verify, records.VerifyCall) and self._run_alive(run)):
            return frozenset()
        return frozenset(placement.assigned_claim_reference(saved.assignment).claim_id
            for episode, key in self.current_assignments.items()
            if (saved := self.assignments.get(key)) is not None and isinstance(saved.state, placement.CurrentAssignment)
            and is_hana_gpu_destination(saved.assignment.destination)
            and (submitted := self.placement_requests.get(episode)) is not None
            and submitted.run == run and isinstance(step := submitted.identity.verify, records.VerifyCall)
            and (step.verb, step.call, step.total) == (verify.verb, verify.call, verify.total)
            and step.position < verify.position)

    def _mac_lane_wait(self, destination: placement.PlacementDestination, purpose: placement.PlacementPurpose,
                       keys: PlacementEvidenceKeys, assignments: list[records.SavedPlacementAssignment]
                       ) -> PlacementCandidateWait | placement.AllowedHost | MacCopyStopNeeded:
        """Check the current claims before the queue uses a Mac lane."""
        from scripts.mac_test import claim_state, mac_test

        try:
            # The runner checks the lane again.
            paths, claims = _provider_configuration().current_mac_claims(destination.target)
        except (OSError, ValueError):
            return PlacementPassWait("state")
        scope = destination.scope
        for saved in assignments:
            if same_remote_resource(saved.assignment.destination, destination):
                handoff = self._mac_assignment_handoff(saved, scope, purpose, keys, paths, claims)
                if not isinstance(handoff, placement.AllowedHost):
                    return handoff
        mirror_name = scope.name if isinstance(scope, claim_state.RepositoryScope) else ""
        if any(mac_test.claim_lane_status(paths, claim, scope, mirror_name=mirror_name)
               is mac_test.LaneClaimStatus.HELD for claim in claims):
            return PlacementPassWait(placement.PLACEMENT_REASON_TEXT["busy"])
        return placement.AllowedHost()

    def _mac_assignment_handoff(self, saved: records.SavedPlacementAssignment, scope: ClaimScope,
                                purpose: placement.PlacementPurpose, keys: PlacementEvidenceKeys,
                                paths: StatePaths, claims: tuple[HeldClaim, ...]
                                ) -> placement.AllowedHost | PlacementAssignmentWait | MacCopyStopNeeded:
        """Check the lane and identify copies that can release it."""
        from scripts.mac_test import claim_state, mac_test

        wait = PlacementAssignmentWait(saved.assignment)
        if (not isinstance(scope, claim_state.RepositoryScope)
                or not isinstance(saved.assignment.destination.scope, claim_state.RepositoryScope)
                or not isinstance(saved.terminal_report, placement.NoTerminalReport)):
            return wait
        # Row 10. The next run can take over cleanup after the coordinator abandons a pending start.
        abandoned_start = (not self._placement_owner_live(saved.assignment.owner)
                           and (self._ended_claim_holder(saved) or self._unconfirmed_holder_owner_ended(saved))
                           and self._start_pending(saved))
        submitted = self.placement_requests.get(saved.assignment.episode)
        can_give_way = (isinstance(purpose, placement.NormalStep) and submitted is not None
                        and isinstance(submitted.purpose, placement.SpeculativeCopy))
        if not (abandoned_start or can_give_way):
            return wait
        reference = (saved.provider if isinstance(saved.provider, placement.ProviderClaimReference)
                     else placement.assigned_claim_reference(saved.assignment))
        identity = claim_state.ClaimIdentity(reference.claim_id, reference.episode, reference.attempt)
        assigned_claims = tuple(claim for claim in claims if claim_state.claim_identity(claim.record) == identity)
        if can_give_way:
            # Row 26. The grant pass waits until the copy releases the lane.
            holders = tuple(claim for claim in claims if mac_test.claim_lane_status(paths, claim, scope)
                            is not mac_test.LaneClaimStatus.NO_LIVE_CLAIM)
            if holders:
                if all(claim in assigned_claims and mac_test.claim_scope_matches(paths, claim, scope)
                       and not claim.record.get("cleanup_pending") and mac_test.copy_gives_way(claim.record)
                       for claim in holders):
                    return MacCopyStopNeeded(wait, holders)
                return wait
            if isinstance(saved.permission, placement.PermissionConsumed):
                return placement.AllowedHost()
        if not abandoned_start:
            return wait
        if not assigned_claims:
            # An empty file scan cannot prove abandonment while fresh evidence lists the claim.
            evidence = self._provider_release_evidence(saved, keys)
            if (isinstance(evidence, placement.FreshHostEvidence)
                    and any(claim.reference == reference for claim in (*evidence.claims, *evidence.cleanup_claims))):
                return wait
        elif not all(mac_test.cleanup_claim_matches(paths, claim, scope) and mac_test.recoverable_kept_claim(claim.record)
                     for claim in assigned_claims):
            return wait
        return placement.AllowedHost()

    def _use_finished_mac_probe(self, request: wire.PlacementRequest, keys: PlacementEvidenceKeys,
                                mac_busy_refusals: Mapping[str, float], slots_used: int) -> None:
        """Read the candidates again when a waiting Mac probe finished free after the pass prepared them.

        The older waiter then uses its own free reading in this pass, and a younger waiter cannot take its place.
        """
        if not isinstance(request.purpose, placement.NormalStep):
            return
        for candidate in self.placement_eligibility.get(request.episode, ()):
            destination = candidate.destination
            if destination.provider != "mac" or not (isinstance(candidate.eligibility, placement.EvidenceNeeded)
                                                     or _hold_exclusion(request, destination, candidate.eligibility)):
                continue
            key = self.placement_host_keys.get((request.episode, destination))
            reader = self.host_readers.get(key) if key is not None else None
            # Only a reading that arrived after the pass prepared its candidates can change them.
            if key is None or reader is None or reader.latest == self.host_observations.get(key):
                continue
            evidence = self.host_evidence(key)
            if isinstance(evidence, placement.FreshHostEvidence) and isinstance(evidence.eligibility, placement.AllowedHost):
                candidates, local_holder, provider_holders = self._candidate_eligibility(
                    request, keys, mac_busy_refusals, slots_used=slots_used)
                self.placement_eligibility[request.episode] = candidates
                self.local_hold_holders[request.episode] = local_holder
                self.provider_hold_holders[request.episode] = provider_holders
                return

    def _placement_hold(self, request: wire.PlacementRequest, candidate: placement.CandidateEligibility,
                        answers: dict[tuple[str, placement.PlacementDestination], float]) -> PlacementHold | None:
        """Return the hold that keeps a remote destination for a waiting request that can use it now.

        The request can use it when its last reading allowed it or said busy, or when it has no reading.
        A waiting Mac route or Mac pin can also use it after a blocked, backoff or unreachable reading.
        A macOS-only step can also use it while the Mac must answer after a lost run.
        A reading that answered an earlier hold starts no new hold: the request cannot use the destination now.
        On the Mac, that answer stays in the queue order, so a younger waiter cannot start a new hold.
        """
        destination = candidate.destination
        eligibility = candidate.eligibility
        key = self.placement_host_keys.get((request.episode, destination))
        if (key is None or not isinstance(request.purpose, placement.NormalStep)
                or destination.provider in ("local", "scaler")):
            return None
        reader = self.host_readers.get(key)
        if reader is None:
            return None
        pair = (request.episode, destination)
        observed_at = self.host_evidence(key).observed_at
        start = self.placement_holds.get(pair)
        answer = observed_at if start is not None and observed_at >= start else self.placement_hold_answers.get(pair)
        answered = answer == observed_at
        if not (answered and destination.provider == "mac"):
            if not (isinstance(eligibility, placement.EvidenceNeeded)
                    or _hold_exclusion(request, destination, eligibility)):
                return None
            latest = reader.latest
            # After a lost run, each older reading of the Mac is out of date.
            if (isinstance(latest, placement.FreshHostEvidence)
                    and not _waits_for_lost_mac(request, destination, eligibility)
                    and not isinstance(latest.eligibility, placement.AllowedHost)
                    and not _hold_exclusion(request, destination, latest.eligibility)):
                return None
        if answer is not None:
            answers[pair] = answer
        if answered and destination.provider != "mac":
            return None
        return PlacementHold(request.episode, destination, key, observed_at, answered)

    def _held_for_older(self, destination: placement.PlacementDestination, observed_at: float,
                        held: list[PlacementHold], holds: dict[tuple[str, placement.PlacementDestination], float]) -> bool:
        """Keep a destination for an older request whose last reading predates this request's reading.

        The older request's key is probed next. The hold ends when that probe answers, or after one probe time.
        """
        now = self.clock.now()
        for hold in held:
            if not same_remote_resource(hold.destination, destination):
                continue
            if hold.answered or hold.observed_at >= observed_at:
                # On the Mac, the oldest waiter decides. Its answer ends the wait for all younger waiters.
                if destination.provider == "mac":
                    return False
                continue
            reader = self.host_readers.get(hold.key)
            if reader is None:
                continue
            pair = (hold.episode, hold.destination)
            start = holds.get(pair)
            if start is None:
                start = now
                holds[pair] = start
                reader.worker.expedite(hold.key)
            active = now - start <= self._waiting_pass_interval() + reader.timeout
            # A second Mac waiter cannot extend the oldest waiter's hold.
            if active or destination.provider == "mac":
                return active
        return False

    def _held_for_other_reason(self, destination: placement.PlacementDestination, observed_at: float,
                               held: list[PlacementHold], holds: dict[tuple[str, placement.PlacementDestination], float],
                               mac_busy_holds: list[MacBusyHold]) -> bool:
        """Check the shared holds apart from the busy readings for this destination."""
        busy_readings = set(mac_busy_holds)
        other_holds = [hold for hold in held if MacBusyHold(hold.key, hold.observed_at) not in busy_readings]
        if not other_holds:
            return False
        now = self.clock.now()
        # Supply a temporary start for each new hold so the check cannot expedite a probe.
        starts = {(hold.episode, hold.destination): holds.get((hold.episode, hold.destination), now)
                  for hold in other_holds}
        return self._held_for_older(destination, observed_at, other_holds, starts)

    def _mac_busy_hold(self, request: wire.PlacementRequest, candidate: placement.CandidateEligibility) -> MacBusyHold | None:
        """Read a busy result for a waiter that can use this Mac destination."""
        destination = candidate.destination
        busy = placement.TemporaryExclusion("busy")
        if (destination.provider != "mac" or not isinstance(request.purpose, placement.NormalStep)
                or not (isinstance(candidate.eligibility, placement.EvidenceNeeded) or candidate.eligibility == busy)):
            return None
        key = self.placement_host_keys.get((request.episode, destination))
        reader = self.host_readers.get(key) if key is not None else None
        if reader is None:
            return None
        latest = reader.latest
        if isinstance(latest, placement.FreshHostEvidence) and latest.eligibility == busy:
            return MacBusyHold(reader.key, latest.observed_at)
        return None

    def _held_for_mac_busy(self, observed_at: float, holds: list[MacBusyHold], *, expedite: bool) -> bool:
        """Keep the same destination until its busy reading expires."""
        now = self.clock.now()
        interval = self._waiting_pass_interval()
        for hold in holds:
            reader = self.host_readers.get(hold.key)
            if reader is None or now - hold.observed_at > interval + reader.timeout:
                continue
            if (expedite and hold.observed_at < observed_at
                    and self.mac_busy_expedited_at.get(hold.key) != hold.observed_at):
                self.mac_busy_expedited_at[hold.key] = hold.observed_at
                reader.worker.expedite(hold.key)
            return True
        return False

    @staticmethod
    def _placement_job(request: wire.PlacementRequest) -> StepJob | GateJobNotRecorded:
        identity = request.identity
        job = identity.job
        kind = request.constraints.command_kind
        if isinstance(job, GateJobNotRecorded):
            if isinstance(identity.verify, records.VerifyCall):
                job = StepJob(identity.verify.verb)
            elif isinstance(kind, str):
                job = StepJob(kind)
        return job

    def _trace_worker(self) -> memory_trace.TraceWorker | None:
        if isinstance(self.system_reader, OperatingSystemReader):
            worker = self.system_reader.traces
            if isinstance(worker, memory_trace.TraceWorker):
                return worker
        return None

    def _start_remote_trace(self, saved: records.SavedPlacementAssignment, request: wire.PlacementRequest,
                            *, resumed: bool) -> None:
        assignment = saved.assignment
        destination = assignment.destination
        worker = self._trace_worker()
        if worker is None or not isinstance(saved.permission, placement.PermissionConsumed):
            return
        profile = request.profile
        step = profile.step

        def repository() -> str:
            return (profile.repository.name if isinstance(profile.repository, records.RepositoryIdentity)
                    else gate_repository_name(step, profile.repo, profile.worktree))

        if destination.provider == "mac":
            if step not in MEMORY_CHART_STEPS:
                return
            shape = memory_trace.GeneralTraceShape(destination.target, repository(), step, request.constraints.command)
            source = memory_trace.MacRunSamples(f"{assignment.episode}/{assignment.attempt}", shape)
        else:
            local = request.local
            if not isinstance(local, wire.LocalAdmissionContext) or not local.sidecar:
                return
            argv = local.argv
            if destination.provider == "scaler":
                job = self._placement_job(request)
                if step not in GATE_STEPS or not isinstance(job, StepJob) or job.step not in records.GATE_CHART_JOBS:
                    return
                source = memory_trace.AwsGateSamples(Path(local.sidecar), lambda vcpus: gate_trace_shape(
                    f"{destination.target}/{vcpus}", repository(), step, job, argv, request.constraints.command))
            elif is_hana_gpu_destination(destination) and step in MEMORY_CHART_STEPS:
                source = memory_trace.HanaGpuSamples(Path(local.sidecar), lambda vcpus: memory_trace.GeneralTraceShape(
                    f"{destination.target}/{vcpus}", repository(), step, argv))
            else:
                return
        start = memory_trace.TraceResumed(self.clock.now()) if resumed else memory_trace.TraceAtLaunch()
        worker.start(memory_trace.RemoteTraceGrant(assignment.attempt, saved.permission.consumed_at, source, start))

    def _end_remote_trace(self, saved: records.SavedPlacementAssignment, *, abandoned: bool = False) -> None:
        worker = self._trace_worker()
        destination = saved.assignment.destination
        if (worker is None or not isinstance(saved.permission, placement.PermissionConsumed)
                or destination.provider not in ("mac", "scaler") and not is_hana_gpu_destination(destination)):
            return
        report = saved.terminal_report
        status: int | memory_trace.ExitStatusUnavailable = memory_trace.ExitStatusUnavailable()
        if isinstance(report, placement.TerminalAttemptReport):
            wall = report.received_at
            if not abandoned and isinstance(report.outcome, placement.AttemptCompleted):
                status = report.outcome.status
        else:
            wall = self.clock.now()
        worker.release(saved.assignment.attempt, wall, status)

    def _save_terminal_report(self, key: str, saved: records.SavedPlacementAssignment) -> None:
        self.assignments[key] = saved
        if self.current_assignments.get(saved.assignment.episode) == key:
            self._end_remote_trace(saved)

    def _consume_permission(self, request: wire.ConsumePermission) -> wire.FirstAuthorization | wire.DispatchStatus:
        assignment = request.assignment
        key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
        saved = self.assignments.get(key)
        if saved is None:
            return self._placement_status(assignment, "unknown attempt")
        if saved.assignment != assignment:
            return self._placement_status(assignment, "the request differs from the saved assignment")
        if isinstance(saved.state, placement.ClosedAssignment):
            return self._placement_status(assignment, f"the attempt is closed: {saved.state.reason}")
        if self.current_assignments.get(assignment.episode) != key:
            return self._placement_status(assignment, "the attempt is no longer current")
        if isinstance(saved.permission, placement.PermissionConsumed):
            return self._placement_status(assignment, "launch permission was already consumed")
        if (is_mac_linux_guest(assignment.destination)
                and isinstance(setup := self.mac_linux_state, MacLinuxStateUnavailable)):
            return replace(self._placement_status(assignment, setup.reason),
                           permission=placement.NoLaunchPermission(setup.reason))
        if is_mac_linux_guest(assignment.destination) and any(
                _holds_consumed_guest_slot(other) for other in self.assignments.values()):
            return self._placement_status(assignment, "the Mac Linux slot is busy")
        if not isinstance(saved.terminal_report, placement.NoTerminalReport):
            return self._placement_status(assignment, 'the attempt has a terminal report')
        submitted = self.placement_requests.get(assignment.episode)
        if (submitted is None or submitted.constraints.source_key != assignment.source_key
                or submitted.owner != assignment.owner or not self._placement_owner_live(assignment.owner)):
            return self._placement_status(assignment, "assignment owner or source is no longer valid")
        reference = request.claim
        destination = assignment.destination
        try:
            lane = self._lane_eligibility(submitted, destination)
            if not isinstance(lane, placement.AllowedHost):
                lane_reason = lane.reason
                if destination.provider == "scaler" and lane_reason == "off":
                    lane_reason = "The AWS scaler is off"
                refused = self._placement_status(assignment, lane_reason)
                if destination.provider == "mac":
                    return replace(refused, permission=placement.NoLaunchPermission(lane_reason))
                return refused
        except conf.Unusable as error:
            return self._placement_status(assignment, str(error))
        if (not reference.claim_id or reference.episode != assignment.episode or reference.attempt != assignment.attempt
                or reference.provider != destination.provider or reference.target != destination.target
                or reference.scope != destination.scope):
            return self._placement_status(assignment, "claim does not match the assignment")
        if not isinstance(request.holder, placement.ClaimHolderIdentity) or not self._holder_matches(assignment.owner, request.holder):
            return self._placement_status(assignment, "claim holder is not a live coordinator descendant")
        from scripts.build_queue import mac_run
        from scripts.build_targets import mac_linux
        if destination.provider == "scaler":
            from scripts.aws_target import gate_dispatch

            binding = self._aws_gate_binding(assignment)
            if reference != binding.claim:
                return self._placement_status(assignment, "the exact AWS claim does not match")
            try:
                self._require_enabled_scaler(submitted, destination, binding.registry)
                record = gate_dispatch.GateDispatchJournal(binding.journal).require_open(reference, request.holder)
                if record.binding != binding:
                    raise ValueError("The AWS journal names a different binding")
            except (OSError, ValueError) as error:
                return self._placement_status(assignment, f"AWS prelaunch evidence is unavailable. {error}")
        elif destination.target == mac_linux.TARGET:
            # The guest probe reads no claims. The gate holds the Mac claim of its guest run on this host.
            try:
                held = mac_run.claim_held(mac_linux.GUEST_CLAIM_TARGET, reference.claim_id,
                                          request.holder.pid, request.holder.start_time)
            except (OSError, ValueError) as error:
                return self._placement_status(assignment, f"adoption evidence is unavailable: {error}")
            if not held:
                return self._placement_status(assignment, "the exact claim is not adopted")
        else:
            evidence = self._request_host_evidence(submitted, destination)
            if not isinstance(evidence, placement.FreshHostEvidence):
                if is_box_destination(destination):
                    return self._placement_status(assignment, 'adoption evidence is unavailable or stale')
                state = "stale" if isinstance(evidence, placement.StaleHostEvidence) else "unavailable"
                return self._placement_status(assignment, f"adoption evidence is {state}: {evidence.reason}")
            if is_box_destination(destination) and not isinstance(evidence.eligibility, placement.AllowedHost):
                return self._placement_status(assignment, 'The Hana GPU step is no longer eligible' if is_hana_gpu_destination(destination) else 'The Cargo step is no longer eligible')
            if not any(claim.reference == reference and claim.holder == request.holder
                       and claim.session == assignment.session and claim.host == destination.host
                       and claim.generation == evidence.generation for claim in evidence.claims):
                return self._placement_status(assignment, "the exact claim is not adopted")
        from scripts.build_hold import build_hold
        from scripts.build_hold.shared_state_defaults import ssh_hold_target

        with ExitStack() as hold_scope:
            if destination.provider in ("mac", "ssh"):
                try:
                    hold_scope.enter_context(ssh_hold_target(destination.target))
                    # Never wait for the lock here: a release holds it while it sends notices,
                    # and a wait would stop the service for every machine.
                    _ = hold_scope.enter_context(build_hold.release_lock(wait=False))
                    if destination.provider == "mac" or is_mac_linux_guest(destination):
                        from scripts.mac_test import claim_state

                        # Keep the block check and the saved permission under the same lock as publication.
                        target = "" if is_mac_linux_guest(destination) or destination.target == "mac" else destination.target
                        _ = hold_scope.enter_context(claim_state.locked(claim_state.state_paths(target).lock, wait=False))
                except (build_hold.HoldStateChanging, BlockingIOError):
                    reason = placement.TARGET_HOLD_CHANGING
                    return replace(self._placement_status(assignment, reason, check_lifetime=False),
                                   permission=placement.NoLaunchPermission(reason))
                except (OSError, ValueError, override_guard.SharedStateWriteRefused) as error:
                    reason = f"{destination.target} hold state is unreadable: {error}"
                    return replace(self._placement_status(assignment, reason, check_lifetime=False),
                                   permission=placement.NoLaunchPermission(reason))
            hold, _ = self._remote_target_hold(destination, assignment.session, assignment.owner)
            if not isinstance(hold, placement.AllowedHost):
                return replace(self._placement_status(assignment, hold.reason, check_lifetime=False),
                               permission=placement.NoLaunchPermission(hold.reason))
            mac = destination.provider == "mac"
            with self.mac_recovery_lock if mac else nullcontext():
                if mac:
                    switch_check = (target_config.MacSwitchCheck.AT_LAUNCH_PERMISSION
                                    if self._replaces_lost_mac_attempt(submitted, destination)
                                    else target_config.MacSwitchCheck.BEFORE_CLAIM)
                    if reason := self._mac_berth_hold(destination, switch_check):
                        return replace(self._placement_status(assignment, reason, check_lifetime=False),
                                       permission=placement.NoLaunchPermission(reason))
                observed_at = self.clock.now()
                saved = replace(saved, permission=placement.PermissionConsumed(observed_at), provider=reference,
                                holder=request.holder, guest_proof_required=is_mac_linux_guest(destination) and request.guest_proof_required)
                self.assignments[key] = saved
            self._start_remote_trace(saved, submitted, resumed=False)
            # A speculative copy repeats a step of the run, so it is not a step of its own.
            if destination.provider != "local" and not isinstance(submitted.purpose, placement.SpeculativeCopy):
                from scripts.aws_target.hana_placement_adapter import gpu_local_lint

                self._granted(submitted.run, _placed_step(submitted))
                kind = submitted.constraints.command_kind
                # For Hana GPU lint that runs locally, the local grant ends the planned hold.
                if (not is_hana_gpu_destination(destination)
                        or gpu_local_lint(kind if isinstance(kind, str) else "", submitted.constraints.command) is None):
                    self._end_plan_slots(submitted.run, submitted.plan)
                self._authorize_remote_verify_slot(submitted, key)
            self._watch_owner(wire.Owner(request.holder.pid, request.holder.start_time))
            status = wire.DispatchStatus(assignment, saved.state, saved.permission)
            self.ledger["dispatch:" + key] = ReplayEntry(status, LiveGrant())
            if destination.provider != "local":
                self._stage_source_refusal_clear(submitted, observed_at)
            self._schedule_pass()
            self.persist()
        if destination.target == mac_linux.TARGET:
            self.pass_stale = True
        local = submitted.local
        sidecar = local.sidecar if is_box_destination(destination) and isinstance(local, wire.LocalAdmissionContext) else ""
        return wire.FirstAuthorization(assignment, reference, sidecar=sidecar,
                                       item=saved.item or submitted.identity.item)

    def _guest_took_no_run(self, saved: records.SavedPlacementAssignment, request: wire.ClaimFailure) -> bool:
        """A guest gate that consumed its launch permission took no run and ended.

        The no-run report can close a legacy attempt if no start is pending.
        A fresh process read checks the gate because the last system reading can still show it.
        """
        return (is_mac_linux_guest(saved.assignment.destination)
                and isinstance(saved.permission, placement.PermissionConsumed)
                and isinstance(request.claim, placement.NoProviderClaim)
                and request.reason in (MAC_LINUX_NO_ANSWER, MAC_LINUX_START_UNCONFIRMED)
                and not saved.guest_execution_observed
                and isinstance(saved.guest_start, records.GuestStartNotReported)
                and isinstance(saved.confirmed_guest_start, records.GuestStartNotRecorded)
                and self._confirmed_local_holder_ended(saved.holder))

    def _holder_matches(self, owner: placement.SubmittingOwner, holder: placement.ClaimHolderIdentity) -> bool:
        if holder.host != self.host:
            return False
        processes = (dict(self.system_reader.latest.processes) if not isinstance(self.system_reader, NoSystemReader)
                     else self.proc.processes())
        listed = processes.get(holder.pid)
        if listed is None or listed.start != holder.start_time:
            # A holder that started after the last system reading is not in it, or its pid then named
            # another process. So read the processes now.
            processes = self.proc.processes()
            if self.proc.owner_start(holder.pid) != LiveOwnerIdentity(holder.start_time):
                return False
        elif not self._live(wire.Owner(holder.pid, holder.start_time)):
            return False
        if holder.pid == owner.pid and holder.start_time == owner.start_time:
            return True
        return holder.pid in gate.process_tree({owner.pid: owner.start_time}, processes)

    def _refresh_after_mac_busy_refusal(self, destination: placement.PlacementDestination,
                                        report: placement.TerminalAttemptReport) -> None:
        if isinstance(_mac_busy_refusal(destination, report), NoMacBusyRefusal):
            return
        workers = {reader.worker for key, reader in self.host_readers.items()
                   if key.destination.provider == "mac" and key.destination.host == destination.host}
        for worker in workers:
            # Keep the refresh due if a probe started before the refusal.
            worker.expedite_all()

    def _close_placement(self, saved: records.SavedPlacementAssignment, reason: str,
                         retry: placement.RetryDecision, *, persist_change: bool = True) -> None:
        self._schedule_pass()
        self._end_remote_trace(saved)
        assignment = saved.assignment
        key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
        current = self.current_assignments.get(assignment.episode) == key
        request = self.placement_requests.get(assignment.episode)
        if current:
            self._remove_waiter(self.waiters.get(assignment.episode))
            if request is not None:
                saved = self._end_remote_start_hold(request, saved)
                if reason in ("cancelled", "completed"):
                    self._end_placement_rank(request)
                local = request.local
                if (is_box_destination(assignment.destination)
                        and isinstance(saved.permission, placement.PermissionConsumed)
                        and isinstance(local, wire.LocalAdmissionContext) and local.sidecar):
                    sidecar = Path(local.sidecar)
                    for sample in (remote_use.use_path(sidecar), progress.progress_path(sidecar, "json")):
                        try:
                            self.writes.require(sample)
                            sample.unlink(missing_ok=True)
                        except (OSError, override_guard.SharedStateWriteRefused) as error:
                            print(f"memory admission: cannot remove Hana GPU sample {sample}: {error}", file=sys.stderr)
            del self.current_assignments[assignment.episode]
        self.assignments[key] = replace(saved, state=placement.ClosedAssignment(reason), retry=retry)
        if _holds_consumed_guest_slot(saved):
            self.pending_guest_cleanup_actions.add(key)
        self.manual_guest_settlement.discard(key)
        _ = self.guest_cleanup_watches.pop(key, None)
        _ = self.settlement_host_keys.pop(key, None)
        destination = assignment.destination
        worker = self.host_targets.get((destination.provider, destination.target))
        if worker is not None:
            worker.forget_dispatch(key)
        if current and request is not None and self._placement_waiting(request):
            self._save_place(request, self._placement_row(request))
        self._prune_host_evidence()
        if persist_change:
            self.persist()

    def _settle_attempt_reports(self, keys: PlacementEvidenceKeys) -> None:
        for key, saved in tuple(self.assignments.items()):
            assignment = saved.assignment
            if _holds_consumed_guest_slot(saved):
                self._settle_guest_attempt(saved)
                continue
            if _holds_scaler_slot(saved):
                _ = self._settle_aws_dispatch(saved, persist_change=False)
                continue
            if self.current_assignments.get(assignment.episode) != key:
                continue
            report = saved.terminal_report
            if (isinstance(report, placement.TerminalAttemptReport)
                    and isinstance(report.path, placement.DispatchPathPending)
                    and isinstance(report.outcome, (placement.PrelaunchRefused, placement.AttemptCancelled))
                    and (isinstance(saved.provider, placement.NoProviderClaim)
                        or isinstance(report.outcome, placement.PrelaunchRefused)
                        and (saved.provider.episode, saved.provider.attempt) != (assignment.episode, assignment.attempt))
                    and isinstance(saved.permission, placement.PermissionAvailable) and not self._start_pending(saved)):
                report = replace(report, path=placement.DispatchPathSettled())
                saved = replace(saved, terminal_report=report)
            if (isinstance(report, placement.TerminalAttemptReport)
                    and (_final_mac_busy(assignment.destination, report.outcome)
                         or isinstance(report.path, placement.DispatchPathSettled)
                         and not isinstance(report.outcome, placement.AttemptDeclined))):
                self._close_for_report(saved, report)
                continue
            if assignment.destination.provider == "local":
                # A coordinator that ends before its execution report leaves the local assignment current.
                state = self._assignment_state(saved)
                if isinstance(state, placement.ClosedAssignment) and not self._placement_owner_live(assignment.owner):
                    self._close_placement(saved, state.reason, placement.DoNotRetry("coordinator ended"))
                continue
            submitted = self.placement_requests.get(assignment.episode)
            if submitted is None:
                continue
            if isinstance(recovered := self._recovered_hana_dispatch(saved), wire.ExecutionReport):
                _ = self._handle_placement(recovered)
                if self.current_assignments.get(assignment.episode) == key:
                    # The worker already confirmed release for the exact settled decline.
                    updated = self.assignments[key]
                    terminal = updated.terminal_report
                    if (isinstance(terminal, placement.TerminalAttemptReport)
                            and isinstance(terminal.path, placement.DispatchPathSettled)
                            and terminal.outcome == recovered.outcome):
                        self._close_for_report(updated, terminal)
                continue
            if not self._claim_holder_ended(saved):
                _ = self._request_host_evidence(submitted, assignment.destination, keys)
                if not self._provider_claim_released(saved, self._provider_release_evidence(saved, keys)):
                    continue
            if isinstance(report, placement.NoTerminalReport):
                if self._awaits_mac_report(saved):
                    continue
                report = self._lost_report(saved.assignment)
                saved = replace(saved, terminal_report=report)
            self._close_for_report(saved, report)

    def _settle_aws_dispatch(self, saved: records.SavedPlacementAssignment, *,
                             persist_change: bool = True) -> bool:
        """Close an AWS assignment when its journal proves settlement."""
        from scripts.aws_target import gate_dispatch

        assignment = saved.assignment
        binding = self._aws_gate_binding(assignment)
        journal = gate_dispatch.GateDispatchJournal(binding.journal)
        report = saved.terminal_report
        holder = saved.holder
        try:
            if isinstance(saved.permission, placement.PermissionAvailable):
                owner = assignment.owner
                if (isinstance(report, placement.NoTerminalReport)
                        and (owner.host != self.host
                             or owner_may_be_live(self.proc.owner_start(owner.pid), owner.start_time))):
                    return False
                try:
                    record = journal.read()
                except FileNotFoundError:
                    holder = placement.ClaimHolderIdentity(owner.host, owner.pid, owner.start_time)
                    journal.begin(binding, holder)
                else:
                    holder = record.holder
            elif saved.provider != binding.claim:
                return False
            if not isinstance(holder, placement.ClaimHolderIdentity) or holder.host != self.host:
                return False
            if (isinstance(report, placement.NoTerminalReport)
                    and owner_may_be_live(self.proc.owner_start(holder.pid), holder.start_time)):
                return False
            record = journal.read()
            if record.binding != binding:
                return False
        except (OSError, ValueError):
            return False
        settlement = journal.settle(binding.claim, holder)
        if not isinstance(settlement, placement.DispatchPathPending):
            # Settlement fences the workers. Read the final list of worker folders.
            try:
                record = journal.read()
            except (OSError, ValueError):
                return False
            if (record.binding, record.holder, record.state) != (binding, holder, settlement):
                return False
        refusal: placement.AttemptCancelled | placement.PrelaunchRefused | gate_dispatch.NoWorkerRefusal = (
            gate_dispatch.NoWorkerRefusal())
        machine_failure = (isinstance(report, placement.TerminalAttemptReport)
                           and report.outcome == placement.AWS_GATE_MACHINE_FAILURE)
        if (saved.aws_refusal != "none" and isinstance(report, placement.TerminalAttemptReport)
                and isinstance(report.outcome, placement.AttemptCancelled)):
            refusal = report.outcome
        elif record.folders and (isinstance(report, placement.NoTerminalReport)
                                 or not isinstance(report.outcome, placement.AttemptCompleted)):
            refusal = gate_dispatch.worker_refusal(record.folders[-1])
        key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
        if (isinstance(refusal, placement.AttemptCancelled) and saved.aws_refusal == "none"
                or isinstance(refusal, placement.PrelaunchRefused) and not machine_failure
                and (isinstance(report, placement.NoTerminalReport)
                     or isinstance(report.outcome, (placement.PrelaunchRefused, placement.AttemptDeclined))
                     and report.outcome != refusal)):
            # The worker's refusal takes precedence over a generic decline from an old caller.
            report = (replace(report, outcome=refusal) if isinstance(report, placement.TerminalAttemptReport)
                      else placement.TerminalAttemptReport(refusal,
                          placement.DispatchPathPending("launch settlement is pending"), self.clock.now()))
            saved = replace(saved, terminal_report=report, retry=placement.DoNotRetry(refusal.reason),
                            aws_refusal="worker" if isinstance(refusal, placement.AttemptCancelled) else saved.aws_refusal)
            self._save_terminal_report(key, saved)
        if isinstance(settlement, placement.DispatchPathPending):
            settled_holder = holder

            def read_dispatch() -> placement.DispatchPathState:
                observed = journal.settle(binding.claim, settled_holder)
                if not isinstance(observed, placement.DispatchPathPending):
                    return placement.DispatchPathSettled()
                reconcile = getattr(scaler_provider(), "reconcile_dispatch", None)
                if callable(reconcile) and not self.closed and self.current_assignments.get(assignment.episode) == key:
                    _ = cast(Callable[[gate_dispatch.GateDispatchBinding], None], reconcile)(binding)
                return observed

            probe = self._dispatch_settlement_probe(saved, read_dispatch)
            if probe is not None:
                _ = probe[0].dispatch_pending(probe[1])
            return False
        path = placement.DispatchPathSettled()
        if (isinstance(report, placement.TerminalAttemptReport)
                and (isinstance(refusal, placement.AttemptCancelled) or isinstance(report.outcome, placement.AttemptCompleted)
                     or settlement == "launch ended" and report.outcome == placement.AWS_GATE_MACHINE_FAILURE
                     or settlement == "no launch" and isinstance(report.outcome, placement.PrelaunchRefused)
                     or settlement == "no launch" and isinstance(report.outcome, placement.AttemptCancelled)
                     and isinstance(report.path, placement.DispatchPathSettled))):
            terminal = replace(report, path=path)
        elif (settlement == "no launch" and isinstance(report, placement.TerminalAttemptReport)
                and isinstance(report.outcome, placement.AttemptDeclined)):
            terminal = replace(report, outcome=placement.PrelaunchRefused(report.outcome.reason), path=path)
        else:
            terminal = placement.TerminalAttemptReport(placement.AttemptCancelled(
                "The AWS gate ended without a verdict" if settlement == "launch ended" else "no launch"),
                path, self.clock.now())
        self._close_for_report(replace(saved, terminal_report=terminal), terminal, persist_change=persist_change)
        return True

    def _cancel_aws_claim(self, saved: records.SavedPlacementAssignment, reason: str) -> bool:
        """Record the cancel of a consumed AWS claim, and report whether the provider settlement closed it."""
        if isinstance(saved.terminal_report, placement.NoTerminalReport):
            key = execution_identity.attempt_key(saved.assignment.episode, saved.assignment.attempt)
            saved = replace(saved, terminal_report=placement.TerminalAttemptReport(placement.AttemptCancelled(reason),
                placement.DispatchPathPending(AWS_CANCEL_PENDING), self.clock.now()))
            self._save_terminal_report(key, saved)
        return self._settle_aws_dispatch(saved, persist_change=False)

    def _request_settlement(self, request: wire.SettlementRequest) -> wire.Ok | wire.Refused:
        assignment = request.assignment
        key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
        saved = self.assignments.get(key)
        scaler = assignment.destination.provider == "scaler"
        if (not (scaler or is_mac_linux_guest(assignment.destination))
                or saved is None or saved.assignment != assignment):
            return wire.Refused("settlement requires the exact scaler or Mac Linux assignment")
        if not isinstance(saved.permission, placement.PermissionConsumed):
            return wire.Refused("settlement requires consumed launch permission")
        if isinstance(saved.state, placement.ClosedAssignment):
            return wire.Ok()
        if self.current_assignments.get(assignment.episode) != key:
            return wire.Refused("the attempt is not current")
        outcome = SCALER_SETTLEMENT_REQUESTED if scaler else GUEST_SETTLEMENT_REQUESTED
        saved = self._record_settlement_request(key, saved, outcome, guest_requested_by_coordinator=not scaler)
        if scaler and not self._settle_aws_dispatch(saved):
            self.persist()
        self._schedule_pass()
        return wire.Ok()

    def _record_settlement_request(self, key: str, saved: records.SavedPlacementAssignment,
                                   outcome: placement.AttemptDeclined, *,
                                   guest_requested_by_coordinator: bool = False) -> records.SavedPlacementAssignment:
        report = saved.terminal_report
        if isinstance(report, placement.NoTerminalReport):
            report = placement.TerminalAttemptReport(outcome,
                placement.DispatchPathPending("launch settlement is pending"), self.clock.now())
        elif not (guest_requested_by_coordinator and report.outcome == GUEST_SETTLEMENT_REQUESTED
                  and not saved.guest_settlement_requested_by_coordinator):
            return saved
        saved = replace(saved, terminal_report=report,
                        guest_settlement_requested_by_coordinator=guest_requested_by_coordinator)
        self._save_terminal_report(key, saved)
        self.persist()
        self._schedule_pass()
        return saved

    def _settle_guest_attempt(self, saved: records.SavedPlacementAssignment) -> None:
        assignment = saved.assignment
        episode = assignment.episode
        attempt_key = execution_identity.attempt_key(episode, assignment.attempt)
        previous = saved.terminal_report
        settlement_requested = (isinstance(previous, placement.TerminalAttemptReport)
                                and previous.outcome == GUEST_SETTLEMENT_REQUESTED)
        inferred_request = settlement_requested and not saved.guest_settlement_requested_by_coordinator

        def holds_slot() -> bool:
            active = self.assignments.get(attempt_key)
            return (not self.closed and attempt_key not in self.manual_guest_settlement
                    and active is not None and _holds_consumed_guest_slot(active))

        def may_reconcile() -> bool:
            if probe is None:
                return False
            limit = _guest_wait_limit()
            interval = limit if isinstance(limit, int) else probe[0].interval
            started = self.guest_reconcile_starts.get(attempt_key, float("-inf"))
            now = self.clock.now()
            return (now < started or now >= started + interval) and holds_slot()

        def read_dispatch() -> placement.DispatchPathState:
            holder = saved.holder
            legacy_holder_ended = not saved.guest_proof_required and isinstance(holder, placement.ClaimHolderIdentity) and all(
                identity.host == self.host
                and not owner_may_be_live(self.proc.owner_start(identity.pid), identity.start_time)
                for identity in (holder, assignment.owner))
            result = guest_settlement(episode, placement.scaler_attempt_number(assignment.attempt),
                holds_slot=may_reconcile,
                reconcile_started=partial(self._record_guest_reconcile_start, attempt_key),
                legacy_holder_ended=legacy_holder_ended)
            if (settlement_requested and isinstance(result, placement.DispatchPathSettled)
                    and not _guest_start_observed(saved)
                    and isinstance(saved.provider, placement.ProviderClaimReference)):
                try:
                    if _guest_no_start_proven(saved.provider):
                        return GuestNoStartSettled()
                except (OSError, conf.Unusable):
                    # Keep the provider's settlement for an explicit request.
                    if inferred_request:
                        raise
            return result

        probe = self._dispatch_settlement_probe(saved, read_dispatch)
        settlement = None if probe is None else probe[0].dispatch_settlement(probe[1])
        if (settlement is None
                or (settled_at := self._guest_settlement_ready_at(saved, settlement.observed_at)) is None):
            if probe is not None and not self._awaits_mac_report(saved) and self._close_guest_outage(saved, probe[0]):
                return
            if settlement is None:
                self._check_guest_cleanup(attempt_key, saved)
            self.assignments[attempt_key] = self._expire_guest_replacement(saved)
            return
        _ = self.guest_cleanup_watches.pop(attempt_key, None)
        if self._awaits_mac_report(saved, settlement=settlement):
            return
        expired = self._expire_guest_replacement(saved, checked_at=settled_at)
        report = expired.terminal_report
        # A resubmit without no-start proof cannot retry if the coordinator ends.
        may_have_started = _guest_start_observed(saved) or (
            inferred_request and not isinstance(settlement.result, GuestNoStartSettled))
        if may_have_started and (isinstance(report, placement.NoTerminalReport)
                or isinstance(report.outcome, placement.AttemptDeclined | placement.PrelaunchRefused)):
            report = placement.TerminalAttemptReport(
                placement.AttemptCancelled("The Mac Linux guest ended without a verdict"),
                placement.DispatchPathSettled(), self.clock.now())
        elif (isinstance(settlement.result, GuestNoStartSettled)
                and isinstance(report, placement.TerminalAttemptReport)
                and report.outcome == GUEST_SETTLEMENT_REQUESTED):
            report = replace(report, outcome=GUEST_SETTLED_WITHOUT_START)
        terminal = (replace(report, path=placement.DispatchPathSettled())
                    if isinstance(report, placement.TerminalAttemptReport) else self._lost_report(saved.assignment))
        # Keep the settlement time for a reused submission after the worker forgets the attempt.
        submitted = self.placement_requests.get(episode)
        saved_terminal = (replace(terminal, received_at=settled_at) if submitted is not None
                          and (assignment.owner != submitted.owner or assignment.since != submitted.since) else terminal)
        self._close_for_report(replace(expired, terminal_report=saved_terminal), terminal, persist_change=False)

    def _close_guest_outage(self, saved: records.SavedPlacementAssignment, worker: HostEvidenceWorker) -> bool:
        """Require a full outage and a confirmed coordinator exit."""
        assignment = saved.assignment
        attempt = execution_identity.attempt_key(assignment.episode, assignment.attempt)
        report = saved.terminal_report
        if (self.current_assignments.get(assignment.episode) != attempt or attempt in self.manual_guest_settlement
                or isinstance(report, placement.TerminalAttemptReport)
                and isinstance(report.outcome, placement.AttemptCompleted)):
            return False
        outage = worker.guest_outage_for(saved)
        if outage is None:
            return False
        limit = _guest_wait_limit()
        owner = assignment.owner
        if (not isinstance(limit, int) or self.clock.monotonic() < outage.started_monotonic + limit
                or owner.host != self.host or owner_may_be_live(self.proc.owner_start(owner.pid), owner.start_time)):
            return False
        with worker.lock:
            if worker.guest_outage_for(saved) is not outage:
                return False
            loss = placement.AttemptLost(placement.MacOutage.GUEST_END_UNPROVEN, outage.fence.reported_at)
            self._close_lost_attempt(saved, loss, self.clock.now())
        return True

    def _expire_guest_replacement(self, saved: records.SavedPlacementAssignment, *,
                                  checked_at: float | None = None) -> records.SavedPlacementAssignment:
        report = saved.terminal_report
        if (_guest_retry_released(saved) or _guest_start_observed(saved)
                or not isinstance(report, placement.TerminalAttemptReport)
                or not isinstance(report.outcome, placement.AttemptDeclined | placement.PrelaunchRefused)):
            return saved
        limit = _guest_wait_limit()
        now = self.clock.now() if checked_at is None else checked_at
        if isinstance(limit, int) and now < report.received_at + limit:
            return saved
        if checked_at is None and self._awaits_mac_report(saved):
            return saved
        reason = _guest_wait_timeout(saved.assignment.attempt, limit)
        return replace(saved, terminal_report=replace(report, outcome=placement.AttemptCancelled(reason)),
                       retry=placement.DoNotRetry(reason))

    def _dispatch_settlement_probe(self, saved: records.SavedPlacementAssignment,
                                   read: Callable[[], placement.DispatchPathState],
                                   ) -> tuple[HostEvidenceWorker, DispatchEvidenceProbe] | None:
        """Retain the attempt's probe until closure, even if its host evidence key changes."""
        if not isinstance(self.last_usable_configuration, records.MemoryConfig):
            return None
        assignment = saved.assignment
        attempt = execution_identity.attempt_key(assignment.episode, assignment.attempt)
        key = self.settlement_host_keys.get(attempt)
        if key is None:
            submitted = self.placement_requests.get(assignment.episode)
            evidence_key = self._placement_evidence_key(submitted, assignment.destination) if submitted is not None else None
            if isinstance(evidence_key, placement.HostEvidenceKey) and submitted is not None:
                key = evidence_key
                self.host_requests[key] = submitted
            else:
                key = placement.HostEvidenceKey(assignment.destination, assignment.session, (), "")
            self.settlement_host_keys[attempt] = key
        reader = self._host_evidence_reader(key, self.last_usable_configuration.waiting_pass_seconds)
        return reader.worker, DispatchEvidenceProbe(key, saved, read)

    def _retry_declined_placement(self, assignment: placement.PlacementAssignment, reason: str, received_at: float,
                                  wait: float, kind: placement.DeclineKind) -> placement.RetryDecision:
        request = self.placement_requests.get(assignment.episode)
        pin = NO_PIN
        if assignment.destination.provider == "scaler" and request is not None:
            pin = (request.constraints.aws_only if request.identity.gate_targets is not None
                   else command_pin(request.constraints.command))
        pinned_host = request is not None and isinstance(request.constraints.selection, placement.PinnedHost)
        return placement.retry_decision(assignment.destination, reason, received_at, wait, kind, gate_pin=pin,
                                        pinned_host=pinned_host)

    def _close_for_report(self, saved: records.SavedPlacementAssignment, report: placement.TerminalAttemptReport, *,
                          persist_change: bool = True) -> None:
        outcome = report.outcome
        assignment = saved.assignment
        if (assignment.destination.provider == "local" and isinstance(outcome, placement.PrelaunchRefused)
                and (reservation := self.reservations.get(assignment.episode)) is not None):
            with retry_cleanup(Path(reservation.path)):
                self._end(assignment.episode, LocalGrantReturned())
            if assignment.episode in self.reservations:
                return
        if isinstance(outcome, placement.AttemptCompleted):
            submitted = self.placement_requests.get(assignment.episode)
            if (submitted is not None and assignment.destination.provider != "local"
                    and submitted.owner == assignment.owner and submitted.since == assignment.since):
                if not isinstance(submitted.purpose, placement.SpeculativeCopy):
                    self._released(submitted.run, _placed_step(submitted), outcome.status)
                elif outcome.status == 0:
                    self._copy_passed(submitted.run)
            self._close_placement(saved, "completed", placement.DoNotRetry("command result is final"),
                                  persist_change=persist_change)
        elif isinstance(outcome, placement.AttemptCancelled):
            self._close_placement(saved, "cancelled", placement.DoNotRetry(outcome.reason),
                                  persist_change=persist_change)
        elif isinstance(outcome, execution_identity.HanaCommandAdmissionRefused):
            self._close_placement(saved, outcome.reason,
                placement.retry_decision(saved.assignment.destination, outcome, report.received_at,
                                         self._decline_wait_seconds()),
                persist_change=persist_change)
        elif isinstance(outcome, (placement.PrelaunchRefused, placement.AttemptDeclined)):
            # The queue asked for this settlement; AWS did not decline, so the run takes the next placement at once.
            wait = 0.0 if outcome.reason == SCALER_SETTLEMENT_REQUESTED.reason else self._decline_wait_seconds()
            self._close_placement(saved, outcome.reason,
                saved.retry if isinstance(saved.retry, placement.RetryAt) else
                self._retry_declined_placement(assignment, outcome.reason, report.received_at,
                    wait, outcome.decline_kind if isinstance(outcome, placement.PrelaunchRefused) else "temporary"),
                persist_change=persist_change)

    def _report_lost_attempt(self, request: wire.ExecutionReport, outcome: placement.AttemptLost) -> wire.DispatchStatus:
        assignment = request.assignment
        key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
        saved = self.assignments.get(key)
        submitted = self.placement_requests.get(assignment.episode)
        if (saved is None or saved.assignment != assignment or submitted is None
                or (submitted.owner, submitted.since) != (assignment.owner, assignment.since)):
            return self._placement_status(assignment, "the attempt is no longer current", check_lifetime=False)
        if self.current_assignments.get(assignment.episode) != key or not isinstance(saved.state, placement.CurrentAssignment):
            return self._placement_status(assignment, "the attempt is no longer current", check_lifetime=False)
        destination = assignment.destination
        target_matches = (destination.provider == "mac" if outcome.evidence is placement.MacOutage.MAC_STATUS_MISSING
                          else is_mac_linux_guest(destination))
        if (not target_matches or not isinstance(saved.permission, placement.PermissionConsumed)
                or not isinstance(request.claim, placement.ProviderClaimReference) or request.claim != saved.provider):
            return self._placement_status(assignment, "the outage does not match the authorized attempt",
                                          check_lifetime=False)
        previous = saved.terminal_report
        if (isinstance(previous, placement.TerminalAttemptReport)
                and previous.outcome != GUEST_SETTLEMENT_REQUESTED):
            return self._placement_status(assignment, "the attempt already has a terminal report", check_lifetime=False)
        now = self.clock.now()
        # A settled native path reports a confirmed restart after exact cleanup.
        # A pending path still needs the full outage wait.
        if not (outcome.evidence is placement.MacOutage.MAC_STATUS_MISSING
                and isinstance(request.path, placement.DispatchPathSettled)):
            limit = _guest_wait_limit()
            if not isinstance(limit, int) or not now >= outcome.outage_since + limit:
                return self._placement_status(assignment, "the Mac outage wait has not expired", check_lifetime=False)

        self._close_lost_attempt(saved, outcome, now, submitted=submitted)
        self.persist()
        self._publish_replies(self._project_replies(self._full_queue_order(self._ranked_waiters())))
        return self._placement_status(assignment, check_lifetime=False)

    def _close_lost_attempt(self, saved: records.SavedPlacementAssignment, outcome: placement.AttemptLost,
                            now: float, *, submitted: wire.PlacementRequest | None = None) -> None:
        assignment = saved.assignment
        key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
        destination = assignment.destination
        self.mac_outages[destination.target] = MacOutageFence(now)
        terminal = placement.TerminalAttemptReport(outcome, placement.DispatchPathSettled(), now)
        self._close_placement(replace(saved, terminal_report=terminal), "lost", placement.RetryAt(0),
                              persist_change=False)
        _ = self.execution_evidence.pop(key, None)
        if (submitted is not None and isinstance(saved.permission, placement.PermissionConsumed)
                and self._placement_waiting(submitted)):
            self._pin_lost_run(submitted, saved.permission.consumed_at)
        # Offers made before the outage cannot authorize a start.
        for offer in tuple(self.assignments.values()):
            if (offer.assignment.destination.target == destination.target
                    and isinstance(offer.state, placement.CurrentAssignment)
                    and isinstance(offer.permission, placement.PermissionAvailable)
                    and isinstance(offer.terminal_report, placement.NoTerminalReport)):
                self._close_placement(offer, placement.MAC_OUTAGE_WAIT, placement.RetryAt(0), persist_change=False)

    def _placement_refusal(self, request: wire.PlacementRequest) -> wire.Refused | None:
        if request.episode in self.placement_requests:
            return None
        replay = self.placement_replacements.get(self._placement_replacement_key(request.episode, request.owner))
        return replay.reply if replay is not None and isinstance(replay.reply, wire.Refused) else None

    def _handle_placement(self, request: wire.PlacementRequest | wire.ConsumePermission | wire.ClaimFailure | wire.ExecutionReport
                          | wire.PrerequisiteReport | wire.CancelPlacement,
                          connection: Connection | NoConnection = NO_CONNECTION) -> list[wire.Reply]:
        if isinstance(request, wire.ConsumePermission):
            return [self._consume_permission(request)]
        if isinstance(request, wire.ExecutionReport) and isinstance(request.outcome, placement.AttemptLost):
            return [self._report_lost_attempt(request, request.outcome)]
        if isinstance(request, (wire.PrerequisiteReport, wire.CancelPlacement)):
            submitted = self.placement_requests.get(request.episode)
            if submitted is None:
                key = self._placement_replacement_key(request.episode, request.owner)
                replay = self.placement_replacements.get(key)
                config = self.last_usable_configuration
                if (replay is not None and not isinstance(replay.ended_at, LiveGrant) and isinstance(config, records.MemoryConfig)
                        and replay.ended_at > self.clock.now() - config.replay_retention_seconds):
                    return [replay.reply]
                return [wire.Refused(wire.PLACEMENT_REQUEST_MISSING_REASON)]
            if submitted.owner != request.owner:
                return [wire.Refused("placement coordinator does not match")]
            if isinstance(request, wire.PrerequisiteReport):
                if not self._placement_owner_live(request.owner):
                    return [wire.Refused("placement coordinator ended")]
                if self.prerequisites.get(request.episode) == request.prerequisite:
                    return [wire.Ok()]
                self.prerequisites[request.episode] = request.prerequisite
            else:
                if isinstance(connection, Connection):
                    self._record_caller_version(request, connection, persist_change=False)
                saved = self.assignments.get(self.current_assignments.get(request.episode, ""))
                if saved is not None and (saved.assignment.destination.provider == "local"
                        or isinstance(saved.permission, placement.PermissionAvailable) and saved.aws_refusal == "none"):
                    if saved.assignment.destination.provider == "local" and request.episode in self.reservations:
                        try:
                            self._end(request.episode, LocalGrantReturned())
                        except (OSError, ValueError, TypeError, KeyError) as error:
                            return [wire.Refused(f"cannot return the local grant: {error}")]
                    report = saved.terminal_report
                    if (self._start_pending(saved) or (isinstance(report, placement.TerminalAttemptReport)
                            and isinstance(report.path, placement.DispatchPathPending))):
                        key = execution_identity.attempt_key(saved.assignment.episode, saved.assignment.attempt)
                        self.assignments[key] = replace(saved, terminal_report=placement.TerminalAttemptReport(
                            placement.AttemptCancelled(request.reason), placement.DispatchPathPending('provider settlement remains pending'),
                            self.clock.now()))
                    else:
                        self._close_placement(saved, "cancelled", placement.DoNotRetry(request.reason), persist_change=False)
                elif saved is None:
                    self._forget_waiting_placement(submitted)
                elif _holds_scaler_slot(saved) and not self._cancel_aws_claim(saved, request.reason):
                    self._schedule_pass()
                    self.persist()
                    return [self._placement_status(saved.assignment, AWS_CANCEL_PENDING, check_lifetime=False)]
                self._prune_host_evidence()
            self._schedule_pass()
            self.persist()
            return [wire.Ok()]
        if isinstance(request, wire.PlacementRequest):
            if (refusal := self._placement_refusal(request)) is not None:
                return [refusal]
            received_at = self.clock.now()
            if request.episode in self.placement_requests:
                self.placement_heard_at[request.episode] = received_at
            digest = connection.placement_request_digest if isinstance(connection, Connection) else None
            if digest is None:
                digest = hashlib.sha256(wire.encode_request(request).encode().removesuffix(b"\n")).digest()
            _ = self._configuration_changed()
            if (isinstance(self.pending_configuration, NoPass)
                    and request.episode not in self.current_assignments
                    and request.episode not in self.reservations
                    and isinstance(self.published, PublishedReplies)
                    and (published := self.published.placement_waits.get(request.episode)) is not None
                    and published.input_event_count == self.input_event_count
                    and published.request_digest == digest):
                return [published.reply]
            if isinstance(request.run, wire.RunIdentity) and self._replaced(request.run):
                return [self._replaced_refusal(request.run)]
            if (refused := self._replace_option_refusal(request.run, request.identity,
                                              profile_repository_name(request.profile))) is not None:
                return [refused]
            previous = self.placement_requests.get(request.episode)
            if previous is None and (refused := _missing_item_refusal(request.identity.item)) is not None:
                return [refused]
            if not self._placement_owner_live(request.owner):
                if request.owner.host == self.host and not isinstance(self.system_reader, NoSystemReader):
                    pending = self.pending_coordinators.get(request.owner)
                    if pending is None:
                        self.pending_coordinators[request.owner] = PendingCoordinatorEvidence(self.clock.monotonic())
                        self.system_reader.request_read()
                        return [wire.PlacementWait(request.episode, request.since, 0, ())]
                    if self.system_reader.latest.started_monotonic < pending.requested_at:
                        return [wire.PlacementWait(request.episode, request.since, 0, ())]
                if request.owner in self.pending_coordinators:
                    del self.pending_coordinators[request.owner]
                return [wire.Refused("submitting owner is not live on the coordinator")]
            if request.owner in self.pending_coordinators:
                del self.pending_coordinators[request.owner]
            if previous is not None and (previous.owner != request.owner or previous.since != request.since
                    or previous.run != request.run or previous.purpose != request.purpose):
                return [wire.Refused("placement episode changed its owner, start, run or purpose")]
            if previous is not None and previous.identity.run_kind != request.identity.run_kind:
                return [wire.Refused("placement episode changed its run kind")]
            identity = self._source_identity(replace(request, identity=self._placement_identity(request)))
            if isinstance(identity, wire.Refused):
                self.persist()
                return [identity]
            item = previous.identity.item if previous is not None else None
            request = replace(request, identity=replace(identity, item=item or identity.item or records.MISSING_ITEM))
            sent_constraints = request.constraints
            if previous is not None:
                request = replace(request, constraints=episode_constraints(previous.constraints, request.constraints))
            elif (isinstance(folder := request.constraints.cargo_folder, placement.CargoFolder)
                    and any(candidate.destination.provider == "local" for candidate in request.constraints.candidates)):
                try:
                    canonical = canonical_cargo_folder(folder)
                except ValueError as error:
                    return [wire.Refused(str(error))]
                request = replace(request, constraints=replace(request.constraints, cargo_folder=canonical))
            if previous is None:
                self._retire_previous_verify_wait(request)
            self._recover_abandoned_attempt(request)
            if (previous is not None and sent_constraints == previous.constraints
                    and (quiet := self._quiet_repeat(previous, request, digest)) is not None):
                return [quiet]
            if self._needs_mac_linux_state(request):
                setup = self._prepare_mac_linux_state()
                if setup != self.mac_linux_state:
                    self.mac_linux_state = setup
                    self.pass_stale = True
            self._schedule_pass()
            self.placement_requests[request.episode] = request
            self.placement_request_digests[request.episode] = digest.hex()
            self.placement_heard_at[request.episode] = self.clock.now()
            if previous is None:
                self.placement_received_at[request.episode] = received_at
                self.prerequisites[request.episode] = request.prerequisite
            if self._placement_waiting(request):
                self._save_place(request, self._placement_row(request))
            self._watch_owner(request.owner)
            if isinstance(connection, Connection) and (self.park_placements or not self._pass_gap_open()):
                self.persist()
                self.parked_placements.append(ParkedPlacement(request, connection))
                return []
            _ = self.run_pass()
            if self.stopped:
                return []
            return [self._placement_reply(request,
                self.local_hold_holders.get(request.episode, placement.ResourceHolderUnknown()))]
        assignment = request.assignment
        key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
        saved = self.assignments.get(key)
        if saved is None or saved.assignment != assignment:
            return [self._placement_status(assignment, check_lifetime=False)]
        guest = is_mac_linux_guest(assignment.destination)
        current = self.current_assignments.get(assignment.episode) == key
        if isinstance(request, wire.ClaimFailure) and request.reason == MAC_LINUX_START_UNCONFIRMED:
            if _guest_retry_released(saved) and isinstance(request.claim, placement.NoProviderClaim):
                return [self._placement_status(assignment, check_lifetime=False)]
            previous = saved.terminal_report
            if (not current or not _holds_consumed_guest_slot(saved) or not saved.guest_proof_required
                    or not self._guest_took_no_run(saved, request)
                    or isinstance(previous, placement.TerminalAttemptReport)
                    and previous.outcome != GUEST_SETTLEMENT_REQUESTED):
                return [self._placement_status(assignment, "The queue cannot release this guest attempt for retry",
                                               check_lifetime=False)]
            now = self.clock.now()
            report = placement.TerminalAttemptReport(placement.PrelaunchRefused(request.reason),
                placement.DispatchPathPending("Mac Linux settlement is pending"), now)
            self.assignments[key] = replace(saved, terminal_report=report, retry=placement.RetryAt(now),
                                            remote_start_hold=records.RemoteStartHoldEnded())
            del self.current_assignments[assignment.episode]
            self.persist()
            self._schedule_pass()
            return [self._placement_status(assignment, check_lifetime=False)]
        if guest and not current:
            return [self._placement_status(assignment, "the attempt is no longer current", check_lifetime=False)]
        guest_holds_slot = _holds_consumed_guest_slot(saved)
        if (isinstance(request, wire.ExecutionReport) and assignment.destination.provider == "scaler"
                and request.claim != saved.provider):
            return [self._placement_status(assignment, "claim does not match the scaler assignment", check_lifetime=False)]
        if isinstance(request, wire.ClaimFailure):
            local_decline = (assignment.destination.provider == "local"
                             and isinstance(request.claim, placement.NoProviderClaim))
            if (current
                    and (local_decline or isinstance(saved.permission, placement.PermissionAvailable)
                         or request.reason == MAC_LINUX_NO_ANSWER and self._guest_took_no_run(saved, request)
                         or assignment.destination.provider == "scaler"
                         and (request.claim == saved.provider or isinstance(request.claim, placement.NoProviderClaim)))
                    and isinstance(saved.state, placement.CurrentAssignment)):
                if isinstance(saved.terminal_report, placement.TerminalAttemptReport):
                    return [self._placement_status(assignment, 'the attempt already has a terminal report', check_lifetime=False)]
                if assignment.destination.provider == "scaler" and isinstance(request.claim, placement.ProviderClaimReference):
                    if request.claim != saved.provider:
                        return [self._placement_status(assignment, "claim does not match the scaler assignment",
                            check_lifetime=False)]
                elif (isinstance(request.claim, placement.ProviderClaimReference)
                        and not _matches_retained_claim(assignment.destination, request.claim)):
                    return [self._placement_status(assignment, "retained claim does not match the assigned provider scope",
                        check_lifetime=False)]
                if isinstance(connection, Connection):
                    self._record_caller_version(request, connection, persist_change=False)
                terminal = placement.TerminalAttemptReport(placement.PrelaunchRefused(request.reason),
                    placement.DispatchPathPending('provider settlement remains pending'), self.clock.now())
                self._end_failed_pin(assignment, request.reason)
                self._refresh_after_mac_busy_refusal(assignment.destination, terminal)
                retained = request.claim if isinstance(request.claim, placement.ProviderClaimReference) else saved.provider
                refused = replace(saved, terminal_report=terminal, provider=retained,
                                  refusal_settings=request.refusal_settings)
                retry = self._retry_declined_placement(assignment, request.reason, terminal.received_at,
                                                        self._decline_wait_seconds(), "temporary")
                if assignment.destination.provider == "scaler":
                    refused = replace(refused, retry=retry)
                    self._save_terminal_report(key, refused)
                    if not self._settle_aws_dispatch(refused):
                        self.persist()
                    self._schedule_pass()
                elif (guest_holds_slot and saved.guest_proof_required) or self._start_pending(saved):
                    self.assignments[key] = replace(refused, retry=retry)
                    self._schedule_pass()
                    self.persist()
                else:
                    terminal = replace(terminal, path=placement.DispatchPathSettled())
                    refused = replace(refused, terminal_report=terminal, retry=retry)
                    if local_decline:
                        self._close_for_report(refused, terminal)
                    else:
                        self._close_placement(refused, request.reason, retry)
        elif (isinstance(saved.permission, placement.PermissionConsumed) and saved.provider == request.claim
                or current and isinstance(saved.permission, placement.PermissionAvailable)
                and _final_mac_busy(assignment.destination, request.outcome)
                and (isinstance(request.claim, placement.NoProviderClaim)
                     or _matches_retained_claim(assignment.destination, request.claim))
                or isinstance(saved.permission, placement.PermissionAvailable)
                and (isinstance(request.outcome, BeforeLaunchRefusal)
                    or isinstance(request.outcome, placement.AttemptCancelled)
                    and isinstance(saved.terminal_report, placement.TerminalAttemptReport)
                    and saved.terminal_report.outcome == request.outcome)
                and isinstance(request.claim, placement.ProviderClaimReference)
                and request.claim.episode == assignment.episode and request.claim.attempt == assignment.attempt
                and request.claim.provider == assignment.destination.provider
                and request.claim.target == assignment.destination.target and request.claim.scope == assignment.destination.scope):
            self._schedule_pass()
            if isinstance(connection, Connection) and (assignment.destination.provider == "scaler" or guest):
                self._record_caller_version(request, connection, persist_change=False)
            evidence = request.evidence
            confirmed = (current
                         and isinstance(saved.state, placement.CurrentAssignment)
                         and isinstance(saved.permission, placement.PermissionConsumed)
                         and confirms_guest_run(assignment, evidence))
            if (isinstance(evidence, execution_identity.ObservedExecution)
                    and isinstance(evidence.identity, execution_identity.GuestExecution)):
                if confirmed:
                    saved = replace(saved, guest_start=evidence.identity, guest_execution_observed=True)
            elif (not is_mac_linux_guest(assignment.destination) or isinstance(saved.permission, placement.PermissionConsumed)
                    or not isinstance(evidence, execution_identity.ObservedExecution)):
                self.execution_evidence[key] = evidence
                if is_mac_linux_guest(assignment.destination) and isinstance(evidence, execution_identity.ObservedExecution):
                    saved = replace(saved, guest_execution_observed=True)
            if confirmed and isinstance(saved.confirmed_guest_start, records.GuestStartNotRecorded):
                saved = replace(saved, confirmed_guest_start=records.ConfirmedGuestStart(self.clock.now()))
            self.assignments[key] = saved
            outcome = request.outcome
            if (isinstance(outcome, (placement.AttemptCompleted, placement.AttemptDeclined, placement.AttemptCancelled))
                    or isinstance(outcome, BeforeLaunchRefusal)
                    and isinstance(request.evidence, execution_identity.ExecutionNotStarted)):
                previous = saved.terminal_report
                path = (placement.DispatchPathPending("Mac Linux settlement is pending")
                        if guest_holds_slot else request.path)
                if (isinstance(previous, placement.NoTerminalReport)
                        or previous.outcome in (SCALER_SETTLEMENT_REQUESTED, GUEST_SETTLEMENT_REQUESTED)
                        and isinstance(previous.path, placement.DispatchPathPending)):
                    received_at = (previous.received_at if isinstance(previous, placement.TerminalAttemptReport)
                                   and previous.outcome == GUEST_SETTLEMENT_REQUESTED else self.clock.now())
                    terminal = placement.TerminalAttemptReport(outcome, path, received_at)
                    retry = saved.retry
                    aws_refusal = saved.aws_refusal
                    if isinstance(outcome, execution_identity.HanaCommandAdmissionRefused):
                        retry = placement.DoNotRetry(outcome.reason)
                    elif (assignment.destination.provider == "scaler" and isinstance(outcome, placement.AttemptCancelled)
                          and request.aws_run_word_refused):
                        retry = placement.DoNotRetry(outcome.reason)
                        aws_refusal = "caller"
                    elif isinstance(outcome, placement.PrelaunchRefused) and not isinstance(retry, placement.RetryAt):
                        retry = self._retry_declined_placement(assignment, outcome.reason, terminal.received_at,
                                                               self._decline_wait_seconds(), outcome.decline_kind)
                    self._save_terminal_report(key, replace(saved, terminal_report=terminal, provider=request.claim,
                                                            retry=retry, aws_refusal=aws_refusal))
                    unit = self._lint_step_unit(assignment)
                    if isinstance(outcome, placement.AttemptCompleted):
                        # List 2681: systemd gives the status of a local lint step; the reported status proves nothing.
                        self._record_step(assignment, outcome.status if unit is None
                                          else step_unit.granted_status(unit.name, unit.command))
                    elif isinstance(outcome, (placement.AttemptDeclined, placement.PrelaunchRefused)):
                        # A decline ends an expired pin, the same as a claim failure (producer 16:14, E1 point 7).
                        self._end_failed_pin(assignment, outcome.reason)
                    if unit is not None:
                        step_unit.remove(unit.name)
                    self._refresh_after_mac_busy_refusal(assignment.destination, terminal)
                elif previous.outcome == outcome:
                    terminal = (replace(previous, path=path)
                        if isinstance(path, placement.DispatchPathSettled) else previous)
                    self.assignments[key] = replace(saved, provider=request.claim, terminal_report=terminal)
            saved = self.assignments[key]
            report = saved.terminal_report
            if current and assignment.destination.provider == "scaler":
                if not self._settle_aws_dispatch(saved):
                    self.persist()
            elif (current and not guest_holds_slot
                    and isinstance(report, placement.TerminalAttemptReport)
                    and (_final_mac_busy(assignment.destination, report.outcome)
                         or isinstance(report.path, placement.DispatchPathSettled)
                         and (guest or not isinstance(report.outcome, placement.AttemptDeclined)))):
                self._close_for_report(saved, report)
            else:
                self.persist()
        if not self.pass_stale:
            self._publish_replies(self._project_replies(self._full_queue_order(self._ranked_waiters())))
        return [self._placement_status(assignment, check_lifetime=False)]

    def _machine_rule(self, request: wire.Request, connection: Connection | NoConnection
                      ) -> wire.Request | wire.Refused | wire.PlacementWait:
        """No caller names a machine; only a producer's permission pins a run (List 2602, L2602 part a).

        The queue makes the route and candidates from the facts field and its configuration. A macos fact needs proof
        unless the run holds a permission for the Mac. A producer's word is its permission, so its step needs no proof.
        The rule checks a permission and does not take it; the assignment takes it, so a retry still finds it (section 4c).
        """
        if isinstance(connection, NoConnection) or not isinstance(request, (wire.PlacementRequest, wire.AdmitRequest)):
            return request
        peer = _peer_pid(connection)
        if isinstance(request, wire.AdmitRequest):
            return request
        placing = request
        kept = self.placement_requests.get(placing.episode)
        if kept is not None and kept.owner == placing.owner:
            kept = self._unpin_closed_machine(kept, placing, peer)
            # A repeat send of the bytes that passed at the first send asks for nothing new: the rule runs once per
            # episode, and a later configuration change cannot refuse the repeat (producer 22:29, K1, K2).
            if self._repeat_send(placing, connection):
                # The repeat passes as the first send did, with the kept route and candidates (producer 00:54, point 2).
                return replace(placing, route=kept.route, constraints=replace(
                    placing.constraints, candidates=kept.constraints.candidates, selection=kept.constraints.selection))
        if isinstance(placing.constraints.command_kind, placement.CommandKindNotSent):
            # Each request sends its command kind; the queue reads no kind from the step name (List 2760).
            return wire.Refused(named_machines.NO_COMMAND_KIND)
        made = self._unpinned_request(placing, peer)
        if isinstance(made, wire.Refused):
            return made
        placing = made
        fact = named_machines.request_fact(placing)
        unreadable = named_machines.unreadable_step(placing) if placing.identity.gate_targets is None else ""
        if fact != target_config.StepFact.MACOS and not unreadable and not self.machine_permissions:
            return placing
        role = self.caller_role(peer)
        if not isinstance(role, named_machines.NotProducer):
            return placing
        held = self._held_permission(role.member_id, role.staff_id, placing)
        permission = held[1] if held is not None else None
        if unreadable and permission is None:
            return wire.Refused(named_machines.unreadable_refusal(unreadable, role)
                                + self._untaken_permission(role.member_id, role.staff_id, placing))
        if fact == target_config.StepFact.MACOS and (permission is None or permission.machine != target_config.MAC_TARGET):
            if not self._is_mac_berth_installer(placing, peer=peer):
                unproved = self._unproved_macos(placing, role, peer)
                if unproved:
                    return wire.Refused(named_machines.fact_refusal(fact, unproved))
        # A tree write and an admit stay on natedev, and a step with no run of its own holds no permission.
        if permission is None or named_machines.writes_tree(placing) or named_machines.admit_only(placing):
            return placing
        if kept is not None and not isinstance(kept.constraints.selection, placement.PinnedHost):
            # The run waits with no pin and keeps its first constraints, so it takes no permission now (List 2754).
            return placing
        pinned = named_machines.pinned_request(self.permitted_candidates(placing, permission), permission)
        if isinstance(pinned, wire.Refused) and fact is not None:
            # The step's fact keeps it off the permitted machine, so the step goes where its fact sends it.
            return placing
        if (isinstance(pinned, wire.PlacementRequest) and fact == target_config.StepFact.MACOS and not unreadable
                and named_machines.offers_mac(placing) and not named_machines.offers_mac(pinned)
                and (kept is None or kept.constraints.selection != placement.PinnedHost(permission.machine))):
            # The permitted machine is no Mac, so the step keeps the Mac and the permission stays for the next run.
            # A step that already waits with the pin keeps it, because its first constraints exclude the Mac.
            return placing
        if isinstance(pinned, wire.PlacementRequest) and self._machine_takes_no_run(pinned, request.route):
            # The machine takes no such run now, so the run goes where it goes with no permission (List 2754).
            if kept is None and held is not None:
                self._note_permission_without_place(held[0], pinned)
            return placing
        if not isinstance(pinned, wire.Refused) and held is not None:
            self.pinned_episodes[pinned.episode] = held[0]
            if isinstance(self._permission_run(permission, _permission_holder(placing)), wire.NoRun):
                # The first waiting run keeps the pin past the permission's end, until its assignment takes it.
                self.machine_permissions[held[0]] = replace(permission, pinned=_permission_holder(placing))
            self.persist()
        return pinned

    def _unpinned_request(self, request: wire.PlacementRequest, peer: int) -> wire.PlacementRequest | wire.Refused:
        """The request with the route, candidates and selection that the queue gives it with no permission."""
        made = self._queue_made(replace(request, route=named_machines.field_route(request)), peer)
        # The page shows the fixed local reason when the configuration excludes every other machine.
        return made if isinstance(made, wire.Refused) else replace(made, route=named_machines.field_route(made))

    def _unpin_closed_machine(self, kept: wire.PlacementRequest, sent: wire.PlacementRequest, peer: int
                              ) -> wire.PlacementRequest:
        """The kept request, with its pin removed when it waits for a machine that takes no such run now (List 2754).

        The run keeps its episode and its arrival time, so it keeps its place. A permission that no run took is free again.
        """
        if (not isinstance(kept.constraints.selection, placement.PinnedHost) or not self._machine_takes_no_run(kept, sent.route)
                or not self._placement_waiting(kept)):
            return kept
        made = self._unpinned_request(sent, peer)
        if isinstance(made, wire.Refused):
            # No other machine takes the run now, so it keeps its pin and its place.
            return kept
        free = replace(kept, route=made.route, constraints=replace(
            kept.constraints, candidates=made.constraints.candidates, selection=made.constraints.selection))
        if free == kept:
            return kept
        self.placement_requests[kept.episode] = free
        key = self.pinned_episodes.pop(kept.episode, None)
        if key in self.machine_permissions and key not in self.pinned_episodes.values():
            permission = self.machine_permissions[key]
            if permission.pinned == _permission_holder(kept):
                self.machine_permissions[key] = replace(permission, pinned=wire.NO_RUN)
        self._schedule_pass()
        self.persist()
        return free

    def _machine_takes_no_run(self, pinned: wire.PlacementRequest, original_route: target_config.StepRoute) -> bool:
        """True for a gate or a hand command whose pinned machine is off or has no open lane for it.

        A gate cannot run on the Mac, even with an open lane.
        A local hand command cannot use a Mac permission.
        A verify step keeps the pin that verify.sh reads.
        A configuration error cannot prove that a lane is closed.
        """
        local_hand = (pinned.constraints.command_kind == placement.HAND_MADE_KIND
                      and isinstance(original_route, target_config.LocalRequired))
        if (pinned.identity.gate_targets is not None or local_hand) and named_machines.offers_mac(pinned):
            return True
        if pinned.identity.gate_targets is None and pinned.constraints.command_kind != placement.HAND_MADE_KIND:
            return False
        try:
            lanes = [self._lane_eligibility(pinned, candidate.destination) for candidate in pinned.constraints.candidates]
        except conf.Unusable:
            return False
        return all(isinstance(lane, placement.FixedExclusion)
                   or isinstance(lane, placement.TemporaryExclusion) and lane.reason in placement.CLOSED_MACHINE_REASONS
                   for lane in lanes)

    def _repository_without_mac_lane(self, pinned: wire.PlacementRequest) -> str:
        """The repository of a request pinned to the Mac whose Mac lane is missing or 0, or empty (List 6427).

        The Mac switch, a hold and a busy Mac do not count. A configuration read error proves nothing.
        """
        destination = pinned.constraints.candidates[0].destination
        name = self._lane_repository(pinned, destination)
        if destination.target != target_config.MAC_TARGET or not name:
            return ""
        try:
            registry = _provider_configuration().read("build_targets")
            closed = (target_config.lane_key_is_missing(registry, target_config.lane_key(destination.target, name))
                      or isinstance(target_config.lane_limit(registry, destination.target, name, required=True),
                                    target_config.ClosedLane))
        except conf.Unusable:
            return ""
        return name if closed else ""

    def _note_permission_without_place(self, key: str, pinned: wire.PlacementRequest) -> None:
        """Keep the run for its wait text, and tell the producer once for each permission (List 6427)."""
        permission, repository = self.machine_permissions[key], self._repository_without_mac_lane(pinned)
        if not repository or pinned.episode in permission.without_place:
            return
        # An episode that was in line at the grant came from the permission before this one.
        told = any(episode not in permission.older for episode in permission.without_place)
        self.machine_permissions[key] = replace(permission, without_place=(*permission.without_place, pinned.episode))
        self.persist()
        if not told:
            self._tell_producer(permission, f"Build queue: your machine permission for {permission.member} on "
                                + f"{permission.machine}, repository {repository}.\n{placement.MAC_PERMISSION_WITHOUT_PLACE}")

    def permitted_candidates(self, request: wire.PlacementRequest, permission: wire.MachinePermission
                             ) -> wire.PlacementRequest:
        """The request with the candidates of the permitted machine, which the configured order can leave out (hana-gpu).

        A caller no longer names the machine, so the queue builds the pinned candidate from its own configuration
        (L2602 part a). A configuration read error keeps the request, and the pin then refuses as before.
        """
        try:
            built = self.step_candidates(request, permission.machine)
        except (OSError, conf.Unusable, target_config.ConfigError):
            return request
        if isinstance(built, str):
            return request
        return replace(request, constraints=replace(request.constraints, candidates=built))

    def _quiet_repeat(self, previous: wire.PlacementRequest, request: wire.PlacementRequest,
                      digest: bytes) -> wire.PlacementWait | None:
        """Keep a repeat that changes no decision, and answer it with the published wait (L2074).

        A verify client asks again with the same request and a new estimate time. The new time only moves the
        estimate expiry, so the next due pass reads the kept request. A pass at once is not needed.
        A repeat that sends other constraints still runs a pass at once, as before.
        """
        config = self.last_usable_configuration
        published = self.published
        if (not isinstance(config, records.MemoryConfig) or not isinstance(published, PublishedReplies)
                or not isinstance(self.pending_configuration, NoPass) or self.pass_stale
                or request.episode in self.current_assignments or request.episode in self.reservations
                or self._needs_mac_linux_state(request) or self.clock.monotonic() >= self._pass_due_at()):
            return None
        wait = published.placement_waits.get(request.episode)
        before, after = previous.profile.estimated_at, request.profile.estimated_at
        if (wait is None or after < before
                or self.clock.now() - before >= config.policy.timing.estimate_refresh_seconds
                or _with_estimate_time(request, before) != previous):
            return None
        self.placement_requests[request.episode] = request
        self.placement_request_digests[request.episode] = digest.hex()
        self._save_place(request, self._placement_row(request))
        published.placement_waits[request.episode] = replace(wait, request_digest=digest)
        return wait.reply

    def _repeat_send(self, request: wire.PlacementRequest, connection: Connection | NoConnection) -> bool:
        """True when the caller sends again the same bytes that the service kept at the episode's first send."""
        previous = self.placement_requests.get(request.episode)
        return (isinstance(connection, Connection) and connection.placement_request_digest is not None
                and previous is not None and previous.owner == request.owner
                and self.placement_request_digests.get(request.episode) == connection.placement_request_digest.hex())

    def _queue_made(self, request: wire.PlacementRequest, peer: int) -> wire.PlacementRequest | wire.Refused:
        """The queue makes the step's candidates and selection from its fields and its own configuration (List 2760).

        A Mac copy's pin from the queue's own records pins the step. A macOS fact selects the Mac, and a linux-only fact
        keeps only the Linux machines (L2602 part a). The queue reads no candidate, selection or settings file of the caller.
        A gate gets its targets the same way.
        """
        if request.identity.gate_targets is not None:
            gate = self.gate_request(request)
            return wire.Refused(gate) if isinstance(gate, str) else gate
        if named_machines.unreadable_step(request):
            return request
        pin = self._queue_pin(request, peer)
        if isinstance(pin, wire.Refused):
            return pin
        fact = named_machines.request_fact(request)
        macos = not pin and fact == target_config.StepFact.MACOS and not named_machines.writes_tree(request)
        try:
            registry = target_config.read_registry()
            # A macOS step selects the Mac: a blocked Mac refuses it at once (List 2760).
            built = self.step_candidates(request, pin or (target_config.macos_target(registry) if macos else ""))
            if not isinstance(built, str) and fact == target_config.StepFact.LINUX_ONLY:
                linux = target_config.linux_targets(registry)
                built = tuple(candidate for candidate in built if candidate.destination.target in linux)
            if not isinstance(built, str) and named_machines.admit_only(request):
                # The wait of an admit can run only a local grant (L5641).
                built = tuple(candidate for candidate in built if candidate.destination.provider == "local") or (
                    "build_targets.conf names no local target")
        except (OSError, conf.Unusable, target_config.ConfigError) as error:
            built = str(error)
        if isinstance(built, str):
            return wire.Refused(f"The queue cannot read its configuration for this step: {built}")
        if isinstance(request.purpose, placement.SpeculativeCopy):
            built = tuple(candidate for candidate in built if candidate.destination.provider != "local")
        selection = placement.PinnedHost(pin) if pin else placement.MacOnlyHost() if macos else placement.ConfiguredOrder()
        return replace(request, constraints=replace(request.constraints, candidates=built, selection=selection))

    def _queue_pin(self, request: wire.PlacementRequest, peer: int) -> str | wire.Refused:
        """The machine that the queue's own records pin a Mac copy to, or empty for another step (List 2760).

        A Mac copy (copy_watch.py) runs on the Mac the same nextest command as a nextest step of the caller's own run.
        The queue binds the target and the command words, so a copy cannot name another machine or run other tests
        (producer 00:54, point 5). The queue refuses a copy that it cannot prove, unless a producer sent it.
        """
        purpose, run = request.purpose, request.run
        if not isinstance(purpose, placement.SpeculativeCopy):
            return ""
        parent = self.placement_requests.get(purpose.parent_episode)
        if (parent is not None and isinstance(run, wire.RunIdentity) and parent.run == run
                and named_machines.copy_of(request.constraints.command, parent.constraints.command)
                and named_machines.run_on_chain(run, peer, proc=self.proc.path)):
            return target_config.MAC_TARGET
        # A producer's word is its permission, so its copy needs no proof.
        if isinstance(self.caller_role(peer), named_machines.NotProducer):
            return wire.Refused(named_machines.COPY_REFUSAL)
        return target_config.MAC_TARGET

    def _unproved_macos(self, request: wire.PlacementRequest, role: named_machines.NotProducer, peer: int) -> str:
        """Why the queue cannot prove the macos fact from the caller or the earlier steps of this run, or empty when it can (List 2602).

        Proof: a Mac command from the cgroup of a Mac job service (the nightly run, the folder sweep), an earlier
        lint step of the run failed on the Mac, or a natedev hold applies to the caller of a lint step, so its judgment goes
        to the Mac. The hold proof reads the kernel's peer process and the staff row's session, not the request.
        The command words decide a lint step, as they decide a tree write; the command kind is the caller's claim.
        """
        run = request.run
        # Only the caller's own run proves a fact: its process must be on the peer's chain (producer 15:01, point 5).
        steps = (self.run_steps.get(records.run_owner(run.pid, run.start_time), wire.RunSteps(run)).steps
                 if isinstance(run, wire.RunIdentity) and named_machines.run_on_chain(run, peer, proc=self.proc.path)
                 else ())
        if ((request.constraints.command_kind in placement.MAC_RUN_KINDS and role.mac_job)
                or any(step.step == "lint" and step.macos and step.status != 0 for step in steps)
                or target_config.command_is_lint(request.constraints.command)
                and self._local_hold_applies(peer, role.session_id)):
            return ""
        return ("it is not a Mac job of the code (the nightly run or the folder sweep), "
                + "no earlier lint step of this run failed on the Mac, and it is not a lint step under a natedev hold")

    def _local_hold_applies(self, peer: int, session: str) -> bool:
        """Check whether a natedev hold in force applies to the peer process, as its lint hold wait read it (List 2602).

        A caller with no staff session, or a peer that is gone, proves nothing (producer 17:00).
        """
        from scripts.build_hold import build_hold
        from scripts.build_targets import build_targets

        started = build_hold.process_start_time(peer, self.proc.path)
        if not session or not started:
            return False
        try:
            directory = build_hold.holder_directory()
            holds = build_hold.home_holds(directory)
            own_key = build_targets.own_hold_key(OwningSession(session) if session else NoOwningSession(), directory)
        except OSError:
            return False
        if not holds.in_force:
            return False
        lineage = build_targets.read_caller_lineage(self.proc.path, peer, started)
        return isinstance(build_targets.blocking_hold(holds, own_key, lineage), build_hold.Holder)

    def _lint_step_unit(self, assignment: placement.PlacementAssignment) -> step_unit.StepUnit | None:
        """The unit that runs a local lint step (List 2681); other steps run with no unit."""
        request = self.placement_requests.get(assignment.episode)
        if (request is None or assignment.destination.provider != "local"
                or not target_config.command_is_lint(request.constraints.command)):
            return None
        return step_unit.StepUnit(step_unit.unit_name(assignment), request.constraints.command)

    def _record_step(self, assignment: placement.PlacementAssignment, status: int | None) -> None:
        """Keep the completed step of a run, so a later step of the run can prove a step fact (List 2602).

        A None status is a lint step whose unit does not prove its result; the queue records no step for it.
        """
        request = self.placement_requests.get(assignment.episode)
        if request is None or not isinstance(request.run, wire.RunIdentity):
            return
        if status is None:
            print(f"memory admission: the lint step unit of {assignment.episode} does not prove its result; no step recorded",
                  file=sys.stderr, flush=True)
            return
        destination = assignment.destination
        target = named_machines.local_machine() if destination.provider == "local" else destination.target
        step = wire.StepResult(_step_name(request.constraints), target, destination.provider == "mac", status)
        key = records.run_owner(request.run.pid, request.run.start_time)
        saved = self.run_steps.get(key, wire.RunSteps(request.run))
        self.run_steps[key] = replace(saved, steps=(*saved.steps, step))

    def _held_permission(self, member_id: str, staff_id: str, request: wire.PlacementRequest
                         ) -> tuple[str, wire.MachinePermission] | None:
        """The permission this run holds, or the unused one it can take before its end time; nothing is taken here.

        A run holds at most one permission. An unused permission goes only to a run that was not in line at the grant,
        in grant order (L2602 part b). Only a permission that covers the caller counts (L3152).
        """
        if not member_id:
            return None
        run, now, changed = _permission_holder(request), self.clock.now(), False
        unused: tuple[str, wire.MachinePermission] | None = None
        for key, permission in list(self.machine_permissions.items()):
            if not permission_covers(permission, member_id, staff_id):
                continue
            owner = self._permission_run(permission, run)
            if run == owner:
                # The pinned run keeps the permission, also when a new grant found it in line (L3116).
                return key, permission
            if isinstance(owner, wire.RunIdentity):
                continue
            if isinstance(permission.run, wire.RunIdentity) or now >= permission.until:
                del self.machine_permissions[key]
                changed = True
            elif unused is None and not self._in_line_at_grant(request, permission):
                unused = key, permission
        if changed:
            self.persist()
        return unused

    def _permission_run(self, permission: wire.MachinePermission, caller: wire.RunIdentity | wire.NoRun
                        ) -> wire.RunIdentity | wire.NoRun:
        """The live run that owns the permission: the run that took it, or the run that it pinned and that waits.

        The end time does not change the owner (fusion 17:50 +07 Dec 18). No other run gets the permission while the owner lives.
        The caller lives, because it asks.
        """
        run = _permission_owner(permission)
        return run if isinstance(run, wire.RunIdentity) and (run == caller or self._run_alive(run)) else wire.NO_RUN

    def _untaken_permission(self, member_id: str, staff_id: str, request: wire.PlacementRequest) -> str:
        """Why a permission of the caller's member does not cover this run, or empty when the member has none (L3116)."""
        for permission in self.machine_permissions.values():
            if not permission_covers(permission, member_id, staff_id):
                continue
            if isinstance(self._permission_run(permission, _permission_holder(request)), wire.RunIdentity):
                return (f" Producer {permission.producer} gave {permission.member} a {permission.machine} permission, "
                        + "and another run of it holds the permission.")
            if self._in_line_at_grant(request, permission):
                return (f" Producer {permission.producer} gave {permission.member} a {permission.machine} permission, "
                        + "and this run was in line at the grant, so the permission goes to the next run.")
        return ""

    def _in_line_at_grant(self, request: wire.PlacementRequest, permission: wire.MachinePermission) -> bool:
        """True when the request's run or step was in line when the producer gave the permission (L2602 part b)."""
        run = request.run
        return request.episode in permission.older or (
            isinstance(run, wire.RunIdentity) and records.run_owner(run.pid, run.start_time) in permission.older)

    def _in_line(self) -> tuple[str, ...]:
        """The run keys and the episodes of the steps the queue holds now: a permission given now skips them."""
        runs = {records.run_owner(request.run.pid, request.run.start_time)
                for request in self.placement_requests.values() if isinstance(request.run, wire.RunIdentity)}
        return tuple(sorted({*self.placement_requests, *runs, *self.run_steps}))

    def _take_permission(self, key: str, holder: wire.RunIdentity, permission: wire.MachinePermission) -> None:
        """The run takes an unused permission; later steps of the same run keep it until the run ends.

        A step outside a run binds it to its one runner process, so a retry of that command keeps the pin (L2602).
        """
        if isinstance(permission.run, wire.RunIdentity):
            return
        self.machine_permissions[key] = replace(permission, run=holder)
        print(f"memory admission: producer {permission.producer} pinned this run of {permission.member} "
              + f"to {permission.machine}: {permission.words}", file=sys.stderr, flush=True)
        self.persist()

    def _take_pinned_permission(self, request: wire.PlacementRequest) -> None:
        """The assignment of a pinned episode takes the producer permission that pinned it (L2602 part a, section 4c).

        The rule only checks the permission, so a send again before the assignment still finds it.
        """
        key = self.pinned_episodes.pop(request.episode, None)
        if key is None:
            return
        # An older state names the unit alone; its unit holds one permission.
        # The rule pinned the episode for the named member of this permission (L3152).
        saved = self.machine_permissions.get(key)
        held = self._held_permission(key.split("\t", 1)[0], saved.named_id if saved is not None else "", request)
        if held is not None and (held[0] == key or "\t" not in key):
            self._take_permission(held[0], _permission_holder(request), held[1])
        self.persist()

    def _end_failed_pin(self, assignment: placement.PlacementAssignment, reason: str) -> None:
        """A pinned run whose machine reservation fails after the permission's end loses the permission (List 2602).

        The run's next request then gets the one-line refusal, so the reservation loop ends. The producer hears it once.
        """
        request = self.placement_requests.get(assignment.episode)
        if request is None or not isinstance(request.run, wire.RunIdentity):
            return
        now = self.clock.now()
        # Only a step declined on the permission's own machine ends it (producer 17:00, point 3).
        destination = assignment.destination
        machine = named_machines.local_machine() if destination.provider == "local" else destination.target
        ended = {holder: permission for holder, permission in self.machine_permissions.items()
                 if permission.run == request.run and permission.machine == machine and now >= permission.until}
        for holder, permission in ended.items():
            del self.machine_permissions[holder]
            end = datetime.fromtimestamp(permission.until, user_zone()).strftime("%Y-%m-%d %H:%M %Z")
            message = (f"Build queue: your machine permission for {permission.member} on {permission.machine} "
                       + f"ended at {end}.\nThe {permission.machine} reservation failed ({reason}), so the run stops.\n"
                       + "Give a new permission if the run must use this machine.")
            print(f"memory admission: the run of {permission.member} pinned to {permission.machine} by producer "
                  + f"{permission.producer} stops: the reservation failed after the permission's end", file=sys.stderr, flush=True)
            self._tell_producer(permission, message)
        if ended:
            self.persist()

    def _tell_producer(self, permission: wire.MachinePermission, message: str) -> None:
        """Send one message about a permission to its producer, outside the admission pass."""
        try:
            thread = threading.Thread(target=self.pin_end_alert_send.send, args=(permission.producer, message),
                                      name="admission-permission-notice", daemon=True)
            thread.start()
        except RuntimeError as error:
            print(f"memory admission: cannot send the permission notice: {error}", file=sys.stderr)

    def _machine_pin(self, request: wire.MachinePinRequest, connection: Connection | NoConnection) -> wire.MachinePin:
        """The machine of the permission that the caller's run holds, or of an unused one; the question takes nothing.

        verify.sh asks at each verify call, so a later step of a run reads the permission that the first step took.
        The end time does not change that answer. A run that was in line at the grant gets no pin (L3152).
        """
        if isinstance(connection, NoConnection) or not self.machine_permissions:
            return wire.MachinePin("")
        role = self.caller_role(_peer_pid(connection))
        if not isinstance(role, named_machines.NotProducer) or not role.member_id:
            return wire.MachinePin("")
        now, run = self.clock.now(), request.run
        older = records.run_owner(run.pid, run.start_time) if isinstance(run, wire.RunIdentity) else ""
        readable = [permission for permission in self.machine_permissions.values()
                    if permission_covers(permission, role.member_id, role.staff_id)
                    and (run == owner if isinstance(owner := self._permission_run(permission, run), wire.RunIdentity)
                         else not isinstance(permission.run, wire.RunIdentity) and now < permission.until
                         and (not older or older not in permission.older))]
        if not readable:
            return wire.MachinePin("")
        # A run that has a permission reads that one, not an older unused permission.
        pin = next((permission for permission in readable if _permission_owner(permission) == run), readable[0])
        return wire.MachinePin(pin.machine, pin.producer, pin.words)

    def _grant_machine_permission(self, request: wire.MachinePermissionRequest,
                                  connection: Connection | NoConnection) -> wire.MachinePermissionGranted | wire.Refused:
        """A producer pins the next run of one staff member to one machine until a time (List 2602)."""
        words, machine, now = request.words.strip(), request.machine.strip(), self.clock.now()
        if not words or not machine:
            return wire.Refused("a machine permission needs a staff member, a machine and the reason in words")
        if request.until <= now:
            return wire.Refused("a machine permission needs an end time in the future")
        if isinstance(connection, NoConnection):
            return wire.Refused("a machine permission needs a local connection")
        role = self.caller_role(_peer_pid(connection))
        if isinstance(role, named_machines.NotProducer):
            return wire.Refused(f"only a producer can give a machine permission; the caller is {role.reason}")
        try:
            machines = target_config.machine_names(target_config.read_registry())
        except target_config.ConfigError as error:
            return wire.Refused(f"the build targets cannot be read, so no permission was given: {error}")
        if machine not in machines:
            return wire.Refused(f"no machine is named {machine}; the machines are {', '.join(machines)}")
        if machine == named_machines.local_machine() and named_machines.RESERVATION_WORDS.search(words.lower()):
            return wire.Refused(f"a {machine} permission needs a test that cannot pass on macOS (\"{words}\"). "
                                + "To keep tests off the Mac, use /build:mac block <why> hours N. Tests skip a held Mac. "
                                + "/build:status shows the hold. The hold ends at its expiry")
        try:
            row = self.member_row(request.member)
        except staff.StaffUnreadable as error:
            return wire.Refused(f"the staff record cannot be read, so no permission was given: {error}")
        if row is None:
            return wire.Refused(f"no one staff member is named {request.member}")
        if row.kind == "producer":
            return wire.Refused(f"{row.name} is a producer and needs no permission")
        holder = named_machines.permission_holder(row)
        key = permission_key(holder, machine, str(row.id))
        earlier = {saved: permission for saved, permission in self.machine_permissions.items()
                   if permission.member_id == holder and permission.machine == machine}
        for permission in earlier.values():
            if isinstance(permission.run, wire.RunIdentity) and self._run_alive(permission.run):
                return wire.Refused(f"a live run of {permission.member} holds a permission for {machine} until the run ends")
        # A run that the old permission pinned and that waits keeps the pin under a new permission of the same name (L3116).
        # A permission of another name keeps its waiting run, because the new one does not name that run (List 6007).
        pinned = self._permission_run(earlier[key], wire.NO_RUN) if key in earlier else wire.NO_RUN
        for saved, permission in earlier.items():
            if isinstance(self._permission_run(permission, wire.NO_RUN), wire.NoRun):
                del self.machine_permissions[saved]
        # The next run goes there: a run or step already in line does not take it (L2602 part b, nate's model).
        older = self._in_line()
        # A run that waits without a place on the Mac keeps its wait text under the new permission (List 6427).
        without_place = tuple(dict.fromkeys(episode for permission in earlier.values()
                                            for episode in permission.without_place if episode in older))
        self.machine_permissions[key] = wire.MachinePermission(
            holder, row.name, role.name, machine, words, request.until, older=older, pinned=pinned, named_id=str(row.id),
            without_place=without_place)
        print(f"memory admission: producer {role.name} pins the next run of {row.name} to {machine}: {words}",
              file=sys.stderr, flush=True)
        self.persist()
        return wire.MachinePermissionGranted(row.name, machine, request.until)

    def _authorize(self, request: wire.Request, uid: int) -> str:
        if isinstance(request, (status_wire.PlacementStatusRequest, status_wire.ParentGateTargets)):
            return ""
        if isinstance(request, wire.EndStepPlanRequest):
            return "" if uid == os.getuid() or self._account(request.run) == uid else "the plan belongs to another account"
        if isinstance(request, wire.VerifyRunSlotRequest):
            if uid != os.getuid() and process_uid(request.owner.pid, self.proc.path) != uid:
                return "Verify process belongs to another account or no longer exists"
            return ""
        if isinstance(request, (wire.PlacementRequest, wire.ConsumePermission, wire.ClaimFailure, wire.ExecutionReport, wire.SettlementRequest,
                                wire.PrerequisiteReport, wire.CancelPlacement)):
            owner = request.owner if isinstance(request, (wire.PlacementRequest, wire.PrerequisiteReport, wire.CancelPlacement)) else request.assignment.owner
            episode = request.episode if isinstance(request, (wire.PlacementRequest, wire.PrerequisiteReport, wire.CancelPlacement)) else request.assignment.episode
            if uid != os.getuid() and (not episode.startswith(f"uid:{uid}:") or self._account(owner) != uid):
                return "placement belongs to another account"
            return ""
        if uid == os.getuid():
            return ""
        if isinstance(request, (wire.QueueMoveRequest, wire.QueueUndoRequest)):
            return "queue moves require the service account"
        if isinstance(request, wire.KeptPlaceEndRequest):
            return "ending a kept place requires the service account"
        if isinstance(request, wire.ServiceReloadRequest):
            return "a service reload requires the service account"
        if isinstance(request, wire.MachinePermissionRequest):
            return "a machine permission requires the service account"
        if isinstance(request, wire.RunWithdrawRequest):
            return "a run withdraw requires the service account"
        if isinstance(request, (wire.BuildHistoryRequest, wire.ViewRequest, wire.ExplainRequest, wire.MineRequest,
                                wire.MachinePinRequest)):
            return ""
        key = (request.episode if isinstance(request, (wire.AdmitRequest, wire.ServiceEstimateRequest, wire.LaunchRequest))
               else request.request_id)
        if not key.startswith(f"uid:{uid}:"):
            return "request belongs to another account"
        if isinstance(request, (wire.AdmitRequest, wire.ServiceEstimateRequest, wire.LaunchRequest)):
            if self._account(request.owner) != uid or not self._live(request.owner):
                return "owner belongs to another account or no longer exists"
            if isinstance(request, wire.AdmitRequest) and isinstance(request.run, wire.RunIdentity):
                if self._account(request.run) != uid or not self._run_alive(request.run):
                    return "run belongs to another account or no longer exists"
            return ""
        if key in self.ledger:
            return ""
        record = next((record for record in self.reservations.values()
                       if record.reservation_id == request.reservation), None)
        if record is None or not record.episode.startswith(f"uid:{uid}:"):
            return "reservation belongs to another account"
        return ""

    def _runner_reply(self, reply: wire.Reply) -> wire.Reply:
        if not isinstance(reply, wire.Admitted):
            return reply
        config = records.read_memory_config()
        return wire.RunnerAdmitted(reply.reservation, reply.need, reply.source, reply.max_path,
            reply.wave_path, reply.sampling_context, reply.cleanup_timing,
            execution=wire.RunnerExecutionTiming(config.program_sample_seconds,
                config.program_stop_seconds, config.peak_wave_seconds))

    def _service_estimate(self, request: wire.ServiceEstimateRequest,
                          configuration: gate.UsableAdmissionConfiguration) -> wire.AdmitRequest:
        config = configuration.config
        estimate = step_estimator.step_estimate(list(request.argv), request.cwd, records.INFER_FROM_ARGV,
            lambda: datetime.fromtimestamp(self.clock.now(), UTC), self.state_dir.parent, config.policy,
            first_peak_bytes=config.program_first_peaks["cargo"],
            share_percent=configuration.peak_history_share_percent,
            build_history_generation=lambda: records.BuildHistoryGeneration(self.build_history_generation),
            location=step_estimator.RepositoryLocation(request.repository, request.worktree))
        label = codec.ci_label(config.ci_label, request.runner, request.job)
        identity = wire.Identity("", label, estimate.profile.step, request.worktree,
                                 item=request.item or records.MISSING_ITEM)
        return ServiceEstimatedAdmission(request.episode, request.owner, request.argv, request.cwd, request.since,
            request.sidecar, identity, records.NoCallRecord(), request.test_width, estimate.profile,
            isinstance(estimate.cache, records.FreshTest), route=request.route, code_version=request.code_version,
            runner=request.runner, job_start=self._request_job_start(request),
            github_run=self._request_github_run(request))

    def _request_job_start(self, request: wire.ServiceEstimateRequest) -> records.CiJobStart:
        """Use the sent job start, or find it for a CI request from an older front that sent none.

        A job start saved with the place of the same episode is kept, so a later failed read cannot drop it.
        """
        if isinstance(request.job_start, records.JobStart) or not request.runner:
            return request.job_start
        place = self.places.get(_place_key(request.owner, request.since))
        if place is not None and place.episode == request.episode and isinstance(place.ci_job_start, records.JobStart):
            return place.ci_job_start
        return self.job_start_reader(request.owner)

    def _request_github_run(self, request: wire.ServiceEstimateRequest) -> records.CiGitHubRun:
        """Use the sent GitHub run, or the one saved with the place of the same episode."""
        if isinstance(request.github_run, records.GitHubRun):
            return request.github_run
        place = self.places.get(_place_key(request.owner, request.since))
        return (place.github_run if place is not None and place.episode == request.episode
                else records.GITHUB_RUN_NOT_RECORDED)

    @staticmethod
    def _stored_caller(session: str, name: str, unit: str, *,
                       members: records.QueueStaff) -> records.QueueCaller:
        caller = records.queue_caller(session, "", "", "", members=members, unit=unit)
        return replace(caller, name=codec.resolve_queue_caller(stored_caller=name, staff_caller=caller.name))

    def _named_identity(self, identity: wire.Identity, *, members: records.QueueStaff) -> wire.Identity:
        caller = self._stored_caller(identity.session_id, identity.name, identity.unit, members=members)
        return replace(identity, name=caller.name, unit=caller.unit)

    def _source_environment(self, owner: wire.Owner | placement.SubmittingOwner) -> dict[str, str]:
        """Read only the source fields of the live submitting process."""
        if isinstance(owner, placement.SubmittingOwner) and owner.host != self.host:
            return {}
        process = self.proc.owner_process(owner.pid)
        if not isinstance(process, gate.ProcessIdentity) or process.start != owner.start_time:
            return {}
        try:
            parts = read_proc_text(self.proc.path / str(owner.pid) / "environ").split("\0")
        except OSError:
            return {}
        return {key: value for part in parts for key, _, value in (part.partition("="),)
                if key in ("BUILDLOG_OWNER_STAFF_ID", "CLAUDE_SESSION_NAME") and value}

    def _source_identity(self, request: wire.AdmitRequest | wire.LaunchRequest | wire.PlacementRequest
                         ) -> wire.Identity | wire.Refused:
        supplied = request.identity
        members = records.queue_staff() if supplied.session_id else records.NO_STAFF_LOOKUP
        identity = self._named_identity(supplied, members=members)
        if identity.name != codec.UNKNOWN_CALLER:
            return identity
        environment = self._source_environment(request.owner)
        staff_id = environment.get("BUILDLOG_OWNER_STAFF_ID", "")
        exported_name = environment.get("CLAUDE_SESSION_NAME", "")
        caller = records.queue_caller("", staff_id, exported_name, "",
                                      members=records.queue_staff() if staff_id else records.NO_STAFF_LOOKUP,
                                      unit=identity.unit)
        if codec.public_queue_text(caller.name):
            return replace(identity, session_id=caller.session_id or identity.session_id, name=caller.name, unit=caller.unit)
        name = exported_name or supplied.name
        if identity.session_id:
            value, given = identity.session_id, f"session id {identity.session_id!r}"
        elif staff_id:
            value, given = staff_id, f"staff id {staff_id!r}"
        elif name and name != codec.UNKNOWN_CALLER:
            value, given = name, f"name {name!r}"
        else:
            value, given = "", ""
        reason = "Refused: this request names no source. "
        reason += (f"The {given} resolves to no staff row and no session name. "
                   + "Run it from a named session, or set CLAUDE_SESSION_NAME." if given
                   else "It gives no session id, staff id or name.")
        source = source_location(request)
        command = (request.argv if isinstance(request, wire.AdmitRequest)
                   else request.constraints.command if isinstance(request, wire.PlacementRequest)
                   else (request.profile.step,))
        alert = SourceAlert(source.alert_key(value, command[0] if command else ""),
                            self._source_refusal_message(request, source, source_command_text(command)))
        prefix = alert.prefix
        for job in reversed(self.source_alert_jobs):
            if job.entry == alert:
                return wire.Refused(reason)
            if isinstance(job.entry, SourceAlertClear) and job.entry.prefix == prefix:
                break
        self.source_alert_jobs.append(SourceAlertJob(alert))
        return wire.Refused(reason)

    def _source_refusal_message(self, request: wire.AdmitRequest | wire.LaunchRequest | wire.PlacementRequest,
                                source: SourceLocation, command: str) -> str:
        owner = request.owner
        machine = owner.host if isinstance(owner, placement.SubmittingOwner) else self.host
        process, parent = f"{owner.pid} unavailable", "unavailable"
        if machine == self.host:
            reading = self.proc.owner_process(owner.pid)
            if isinstance(reading, gate.ProcessIdentity) and reading.start == owner.start_time:
                process = source_process_text(self.proc.path, owner.pid)
                parent = source_process_text(self.proc.path, reading.parent)
        return source_refusal_message(source, observed_at=self.clock.now(), machine=machine,
                                      command=command, process=process, parent=parent)

    def _stage_source_refusal_clear(self, request: wire.AdmitRequest | wire.LaunchRequest | wire.PlacementRequest,
                                    observed_at: float) -> None:
        """Save the clear with the grant before the sender can run it."""
        if not codec.public_queue_text(request.identity.name):
            return
        pending = SourceAlertClear(source_alert_prefix(source_folder(request)), observed_at)
        self.source_alert_jobs.append(SourceAlertJob(pending))

    @staticmethod
    def _placement_identity(request: wire.PlacementRequest) -> wire.Identity:
        identity = request.identity
        session = request.constraints.session
        return replace(identity, session_id=identity.session_id or (
            session.session_id if isinstance(session, OwningSession) else ""),
            step=identity.step or request.profile.step, folder=identity.folder or request.profile.worktree)

    def handle_request(self, request: wire.Request, connection: Connection | NoConnection = NO_CONNECTION
                       ) -> list[wire.Reply]:
        # After an accepted reload, only the new code answers, so the caller can time the reload.
        if self.stopped or isinstance(self.pending_reload, PendingReload):
            return []
        started, cpu_started = self.clock.monotonic(), time.thread_time()
        sampler = self._begin_stack_sample()
        try:
            replies = self._handle_request(request, connection)
            return [] if self.stopped else replies
        finally:
            stacks = sampler.end() if sampler is not None else Counter[tuple[str, ...]]()
            if not self.stopped:
                self._log_request_timing(request, started, cpu_started, stacks)

    def _begin_stack_sample(self) -> stack_sampler.StackSampler | None:
        """Watch the outermost request when a slow limit is set; a nested request keeps the outer watch."""
        if math.isinf(self.request_slow_seconds):
            return None
        if self.stack_sampler is None:
            self.stack_sampler = stack_sampler.StackSampler()
        if self.stack_sampler.watch is not None:
            return None
        self.stack_sampler.begin(self.request_slow_seconds)
        return self.stack_sampler

    def _log_request_timing(self, request: wire.Request, started: float, cpu_started: float,
                            stacks: Counter[tuple[str, ...]]) -> None:
        wall = self.clock.monotonic() - started
        if wall > self.request_slow_seconds:
            cpu = time.thread_time() - cpu_started
            samples = f" samples {stacks.total()}: {stack_sampler.sample_summary(stacks)}" if stacks else ""
            print(f"admission request {type(request).__name__}: wall={wall:.3f}s cpu={cpu:.3f}s{samples}",
                  file=sys.stderr, flush=True)

    def _report_parent_gate(self, request: status_wire.ParentGateTargets,
                            connection: Connection | NoConnection) -> wire.Ok | wire.Refused:
        record = next((row for row in self.reservations.values() if row.reservation_id == request.reservation), None)
        if (record is None or not isinstance(record.place, wire.LocalPlace)
                or not isinstance(record.ending, NotEnding)
                or not isinstance(record.finalization, NoFinalizationIntent) or not isinstance(connection, Connection)):
            return wire.Refused("The parent reservation is unavailable")
        key = self.current_assignments.get(record.episode)
        saved = self.assignments.get(key) if key is not None else None
        if (saved is None or saved.assignment.destination.provider != "local"
                or not isinstance(self._assignment_state(saved), placement.CurrentAssignment)):
            return wire.Refused("The parent reservation has no current queue placement")
        credentials = connection.socket.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        pid, uid, _ = struct.unpack("3i", credentials)
        if ((uid != os.getuid() and self._account(record.owner) != uid)
                or pid not in gate.process_tree({record.owner.pid: record.owner.start_time}, self.proc.processes())):
            return wire.Refused("The gate does not use this parent reservation")
        connection.parent_gate = request
        self._schedule_pass()
        return wire.Ok()

    def _handle_request(self, request: wire.Request, connection: Connection | NoConnection
                        ) -> list[wire.Reply]:
        uid = peer_uid(connection)
        refusal = self._authorize(request, uid)
        if refusal:
            return [wire.Refused(refusal)]
        ruled = self._machine_rule(request, connection)
        if isinstance(ruled, (wire.Refused, wire.PlacementWait)):
            return [ruled]
        request = ruled
        if isinstance(request, wire.MachinePinRequest):
            return [self._machine_pin(request, connection)]
        if isinstance(request, status_wire.PlacementStatusRequest):
            saved = self._saved_assignment(request.episode, request.attempt)
            if isinstance(saved, status_wire.UnknownPlacementStatus):
                return [status_wire.PlacementStatusReply(saved)]
            if request.include_permission:
                permission, report = saved.permission, saved.terminal_report
                # Preserve the launch status for Mac Linux settlement.
                if (is_mac_linux_guest(saved.assignment.destination)
                        and isinstance(report, placement.TerminalAttemptReport)
                        and report.outcome == GUEST_SETTLED_WITHOUT_START):
                    report = replace(report, outcome=GUEST_SETTLEMENT_REQUESTED)
            else:
                permission, report = status_wire.LAUNCH_PERMISSION_NOT_REPORTED, placement.NoTerminalReport()
            status = status_wire.KnownPlacementStatus(saved.assignment, self._assignment_state(saved), saved.provider,
                                                      permission, report)
            return [status_wire.PlacementStatusReply(status)]
        if isinstance(request, wire.VerifyRunSlotRequest):
            # Older clients can still ask. Only a local memory grant takes a slot.
            return [wire.Ok()]
        if isinstance(request, wire.SettlementRequest):
            return [self._request_settlement(request)]
        if isinstance(request, status_wire.ParentGateTargets):
            return [self._report_parent_gate(request, connection)]
        provider_report = isinstance(request, wire.ExecutionReport) and (
            request.assignment.destination.provider == "scaler" or is_mac_linux_guest(request.assignment.destination))
        if (isinstance(connection, Connection) and not provider_report
                and not isinstance(request, (wire.ClaimFailure, wire.CancelPlacement))):
            self._record_caller_version(request, connection,
                persist_change=not isinstance(request, (wire.ConsumePermission, wire.PlacementRequest)))
        if isinstance(request, (wire.PlacementRequest, wire.ConsumePermission, wire.ClaimFailure, wire.ExecutionReport,
                                wire.PrerequisiteReport, wire.CancelPlacement)):
            replies = self._handle_placement(request, connection)
            if (isinstance(request, wire.ConsumePermission) and isinstance(connection, Connection)
                    and not any(isinstance(reply, wire.FirstAuthorization) for reply in replies)):
                self.persist()
            return replies
        if isinstance(request, wire.ServiceEstimateRequest):
            replay = self.ledger.get(request.episode)
            if replay is not None:
                return [self._runner_reply(replay.reply)]
            configuration = self._take_configuration()
            if isinstance(configuration, gate.UnusableAdmissionConfiguration):
                _ = self._run_pass(configuration)
                return [] if self.stopped else [wire.Refused(configuration.reason)]
            request = self._service_estimate(request, configuration)
            self.input_event_count += 1
            self.pending_configuration = configuration
        if isinstance(request, (wire.AdmitRequest, wire.LaunchRequest)) and request.code_version:
            self.caller_versions[records.run_owner(request.owner.pid, request.owner.start_time)] = request.code_version
        if isinstance(request, wire.BuildHistoryRequest):
            return [wire.BuildHistoryReply(self.build_history_generation)]
        if isinstance(request, (wire.ViewRequest, wire.ExplainRequest, wire.MineRequest)):
            if not isinstance(request, wire.ViewRequest):
                if not isinstance(self.pending_configuration, NoPass):
                    _ = self.run_pass()
                elif self.pass_stale and isinstance(self.last_inputs, records.QueueInputs):
                    self._prune_runs()
                    full_order = self._full_queue_order(self._ranked_waiters())
                    if isinstance(self.last_policy, records.AdmissionPolicy):
                        self.last_inputs = self._refresh_pass_slots(self.last_inputs, self._visible_queue_order(full_order))
                        self.last_result = gate.admission_pass(self.last_inputs, self.last_inputs.now, self.last_policy)
                    self.pass_stale = False
                    self._publish_replies(self._project_replies(full_order))
            if self.stopped or self._reload_for_unusable_configuration(self.configuration):
                return []
            if isinstance(self.configuration, gate.UnusableAdmissionConfiguration):
                return [wire.Refused(self.configuration.reason)]
            if (not isinstance(self.last_inputs, records.QueueInputs)
                    or not isinstance(self.last_policy, records.AdmissionPolicy)):
                raise RuntimeError("service has no pass")
            published = self.published
            if not isinstance(published, PublishedReplies):
                raise RuntimeError("service has no published pass")
            if isinstance(request, wire.ViewRequest):
                return [published.view]
            if isinstance(request, wire.ExplainRequest):
                return [published.explain]
            return [wire.MineReply(published.view.reading)]
        if isinstance(request, (wire.QueueMoveRequest, wire.QueueUndoRequest)):
            return self._move_queue(request)
        if isinstance(request, wire.KeptPlaceEndRequest):
            return self._end_kept_place(request)
        if isinstance(request, wire.ServiceReloadRequest):
            return [self._request_reload(request, connection)]
        if isinstance(request, wire.MachinePermissionRequest):
            return [self._grant_machine_permission(request, connection)]
        if isinstance(request, wire.RunWithdrawRequest):
            return self._withdraw_run(request)
        if isinstance(request, wire.EndStepPlanRequest):
            self._end_plan_slots(request.run, records.NoStepPlan(), end=True)
            if self._run_alive(request.run):
                self.ended_step_plans[records.run_owner(request.run.pid, request.run.start_time)] = request.run
            for key, record in self.reservations.items():
                if record.run == request.run and isinstance(record.plan, records.StepPlan):
                    self.reservations[key] = replace(record, plan_ended=True)
            self._schedule_pass()
            self.persist()
            return [wire.Ok()]
        key = request.episode if isinstance(request, (wire.AdmitRequest, wire.LaunchRequest)) else request.request_id
        replay = self.ledger.get(key)
        if replay is not None:
            return [replay.reply]
        configuration = (self.configuration if isinstance(request, (wire.ReleaseRequest, wire.TokenWaitRequest))
                         else self._take_configuration())
        if isinstance(request, (wire.AdmitRequest, wire.LaunchRequest)):
            if (refused := _missing_item_refusal(request.identity.item)) is not None:
                return self._mutation_reply(key, refused)
            if not self._live(request.owner):
                return self._mutation_reply(key, wire.Refused("owner no longer exists"))
            if any(record.owner == request.owner for record in self.reservations.values()):
                return self._mutation_reply(key, wire.Refused("owner already has a reservation"))
            if any(waiting.request.owner == request.owner and episode != key
                   for episode, waiting in self.waiters.items()):
                return self._mutation_reply(key, wire.Refused("owner already has an admission episode"))
            if isinstance(request, wire.AdmitRequest) and isinstance(request.run, wire.RunIdentity) and self._replaced(request.run):
                return self._mutation_reply(key, self._replaced_refusal(request.run))
            if isinstance(request, wire.AdmitRequest) and (refused := self._replace_option_refusal(
                    request.run, request.identity, profile_repository_name(request.profile))) is not None:
                return self._mutation_reply(key, refused)
            try:
                cargo_folder = requested_cargo_folder(request)
            except ValueError as error:
                return self._mutation_reply(key, wire.Refused(str(error)))
            if not isinstance(request, ServiceEstimatedAdmission):
                identity = request.identity
                if isinstance(request, wire.AdmitRequest) and not identity.session_id and isinstance(request.session, OwningSession):
                    identity = replace(identity, session_id=request.session.session_id)
                identity = self._source_identity(replace(request, identity=identity))
                if isinstance(identity, wire.Refused):
                    return self._mutation_reply(key, identity)
                request = replace(request, identity=replace(identity, item=identity.item or records.MISSING_ITEM))
            if (isinstance(request, wire.AdmitRequest) and isinstance(request.place, wire.CloudPlace)
                    and isinstance(group := request.place.group, status_wire.CloudGroup)):
                if (refused := self._register_cloud_group(request.place, group, request.identity)) is not None:
                    return self._mutation_reply(key, refused)
            self._pending_replies[key] = []
            place_key = _place_key(request.owner, request.since)
            landing = landing_test(request, self.proc.path, connection)
            row = self._row(request, self.places.get(place_key, records.NoWaiter()), landing=landing)
            if "move_id" not in row and not (isinstance(request, wire.AdmitRequest)
                                             and isinstance(request.place, wire.CloudPlace)):
                # The run place hands a kept place's move to this id (List 835).
                row["move_id"] = uuid.uuid4().hex
            place = waiter_place(row, key)
            previous = self.waiters.get(key)
            claim = previous.continuation_claim if previous is not None else NoContinuationClaim()
            if previous is not None and previous.connection is not connection:
                self._remove_waiter(previous, claim_disposition=WaiterClaimDisposition.TRANSFER)
            self.waiters[key] = WaitingAdmission(request, row, connection, continuation_claim=claim,
                                                 cargo_folder=cargo_folder, landing=landing)
            self._save_place(request, row, landing=landing)
            self._run_place(request, row, (self.host,))
            self._watch_owner(request.owner)
            if (isinstance(request, wire.AdmitRequest) and request.token_back_at
                    and not isinstance(place.token_left_at, TokenNotLeft)):
                gate.append_queue_time(self.state_dir, {"kind": "token_gap", "episode": key,
                    **gate.queue_life_identity(self.waiters[key].row),
                    "token_left_at": place.token_left_at, "token_back_at": request.token_back_at,
                    "landing_merge": isinstance(landing, LandingTest)}, self.clock.now())
        elif isinstance(request, wire.ReleaseRequest):
            episode = next((episode for episode, record in self.reservations.items() if record.reservation_id == request.reservation), None)
            if episode is not None:
                record = self.reservations[episode]
                # Before _end, so that its save keeps the change. The status of a handoff is not a step result.
                if request.ending == "handed_off":
                    self._handed_off(record.run, _local_step(record))
                else:
                    self._released(record.run, _local_step(record), request.status)
                self._end(episode, FirstStepHandOff(key) if request.ending == "handed_off"
                          else ReleaseStatus(key, request.status))
            self.ledger[key] = ReplayEntry(wire.Ok(), self.clock.now())
        elif isinstance(request, wire.WidthRequest):
            if request.width <= 0:
                return self._mutation_reply(key, wire.Refused("test width must be positive"), request.reservation)
            for episode, record in list(self.reservations.items()):
                if record.reservation_id == request.reservation:
                    updated = replace(record, test_width=records.RequestedTestWidth(request.width),
                                      test_phase_need=gate.NoTestPhaseNeed("not_recorded"))
                    if (isinstance(record.place, wire.LocalPlace)
                            and isinstance(configuration, gate.UsableAdmissionConfiguration)):
                        updated = self._freeze_test_phase_need(updated, configuration.config,
                                                               configuration.peak_history_share_percent)
                    self.reservations[episode] = updated
            live = any(record.reservation_id == request.reservation for record in self.reservations.values())
            self.ledger[key] = ReplayEntry(wire.Ok(), LiveGrant() if live else self.clock.now(), request.reservation)
        else:
            for episode, record in list(self.reservations.items()):
                if record.reservation_id == request.reservation:
                    self._end(episode, TokenWaiting(key, self.clock.now()))
            self.ledger[key] = ReplayEntry(wire.Ok(), self.clock.now())
        if isinstance(request, (wire.ReleaseRequest, wire.TokenWaitRequest)):
            self.persist()
            if (isinstance(self.last_inputs, records.QueueInputs)
                    and isinstance(self.last_policy, records.AdmissionPolicy)):
                self._prune_runs()
                ordered = self._queue_order()
                self.last_inputs = self._refresh_pass_slots(self.last_inputs, ordered)
                self.pass_stale = True
            self._schedule_pass()
            return [self.ledger[key].reply]
        if isinstance(connection, Connection):
            # The pass delivers admission replies on the connection, now or at the next pass.
            ran = self._pass_when_open(configuration)
        else:
            _ = self._run_pass(configuration)
            ran = True
        if isinstance(request, (wire.AdmitRequest, wire.LaunchRequest)):
            replies = self._pending_replies.pop(key, [])
            return replies if ran else []
        return [self.ledger[key].reply]

    def _move_queue(self, request: wire.QueueMoveRequest | wire.QueueUndoRequest) -> list[wire.Reply]:
        key = "queue-move:" + request.request_id
        previous = self.ledger.get(key)
        if previous is not None:
            return [previous.reply]
        if isinstance(self.configuration, gate.UnusableAdmissionConfiguration):
            reason = self.configuration.reason
            self._log_queue_move_refusal(request, reason, self.move_line.revision)
            return [wire.Refused(reason)]
        ranked = self._ranked_waiters()
        full_order = self._full_queue_order(ranked)
        hidden = self._hidden_speculative_waits()
        rows = self._published_queue_order(self._visible_queue_order(full_order), hidden)
        positions = self.published.wait_positions if isinstance(self.published, PublishedReplies) else {}
        line = self._current_move_line(rows, self._movable_wait_ids(check_owners=True) - hidden, positions)
        result = self._move_destination(request, self.move_revision, ranked)
        if isinstance(result, wire.QueueMoveConflict):
            self._log_queue_move_refusal(request, result.reason, line.revision)
            return self._mutation_reply(key, result)
        reply, undo_anchor = result
        self.ledger[key] = ReplayEntry(reply, self.clock.now(), undo_anchor=undo_anchor)
        self.pass_stale = True
        self._schedule_pass()
        self.persist()
        self._publish_moved_queue(line, reply.line)
        return [reply]

    @staticmethod
    def _log_queue_move_refusal(request: wire.QueueMoveRequest | wire.QueueUndoRequest, reason: str,
                                current_revision: str) -> None:
        revisions = f"requested revision {request.revision!r}, current revision {current_revision}"
        print(f"memory admission: queue move {request.request_id!r} refused for {request.row_id!r}: "
              + f"{reason} ({revisions})", file=sys.stderr)

    def _publish_moved_queue(self, previous: records.QueueMoveLine, line: records.QueueMoveLine) -> None:
        published = self.published
        if previous == line or not isinstance(published, PublishedReplies):
            return
        reading = published.view.reading
        if reading.view.move_line != previous:
            published.placement_waits.clear()
            return
        by_id = {row[1].get("move_id", ""): (row, step)
                 for row, step in zip(reading.ordered, reading.view.waiting, strict=True)}
        pairs = [by_id[row_id] for row_id in self.move_revision.full_order if row_id in by_id]
        ordered = [row for row, _ in pairs]
        waiting = tuple(step for _, step in pairs)
        reading = replace(reading, ordered=ordered, view=replace(reading.view, waiting=waiting, move_line=line))
        reading = replace(reading, held_places=numbered_kept(reading.held_places, line))
        reading = self._with_cloud_wait_order(reading, self._full_queue_order(self._ranked_waiters()))
        positions = wait_positions(reading)
        view = wire.ViewReply(reading)
        self._publish_replies(replace(published, view=view, wait_positions=positions, placement_waits={},
                                      view_bytes=b"", mine_bytes=b""))

    def _move_destination(self, request: wire.QueueMoveRequest | wire.QueueUndoRequest, revision: QueueMoveRevision,
                          ranked: list[tuple[Path, records.RankedWaiter]]
                          ) -> tuple[wire.QueueMoved, QueueAnchor] | wire.QueueMoveConflict:
        line, full_order = revision.line, revision.full_order
        # A move applies in any queue state; only a row that left the queue refuses it (List 944).
        left = wire.QueueMoveConflict(line, "That step left the queue.")
        unavailable = wire.QueueMoveConflict(line, "Undo not available")
        row_id = request.row_id
        undo = isinstance(request, wire.QueueUndoRequest)
        old_index = next((index for index, member in enumerate(line.order())
                          if member.row_id == row_id and member.movable), None)
        if old_index is None:
            return unavailable if undo else left

        if isinstance(request, wire.QueueUndoRequest):
            saved = self.ledger.get("queue-move:" + request.move_request_id)
            if (saved is None or not isinstance(saved.reply, wire.QueueMoved) or saved.reply.row_id != row_id
                    or isinstance(saved.undo_anchor, NoQueueUndoAnchor)):
                return unavailable
            destination = saved.undo_anchor
            if isinstance(destination, QueueRowAnchor) and destination.row_id not in full_order:
                return wire.QueueMoveConflict(line, "The old neighbor left the queue.")
        elif isinstance(request.destination, wire.QueueHeadDrop):
            destination = QueueHeadAnchor()
        else:
            destination = self._drop_beside_remaining_row(request.destination, request.revision, revision, row_id)

        group = self._move_group(full_order, row_id)
        notice = ""
        if group != full_order:
            group_head = group[0] == full_order[0]
            neighbor = (destination.neighbor if isinstance(destination, wire.QueueDrop) else
                        destination.row_id if isinstance(destination, QueueRowAnchor) else "")
            if neighbor and neighbor not in group:
                remaining = tuple(member for member in group if member != row_id)
                destination = queue_anchor_at(remaining, len(remaining) if group_head else 0)
                notice = ("The move stops at the end of the merge test group." if group_head else
                          "The move stops at the start of the standard group.")
            elif isinstance(destination, QueueHeadAnchor) and not group_head and not undo:
                notice = "The move stops at the start of the standard group."
        protected = sum(member in self.lost_move_ids for member in group)
        group_revision = replace(revision, full_order=group, first_place=protected)
        preview = preview_queue_move(group_revision, row_id, destination)
        if preview is None:
            return unavailable if undo else left
        previous_anchor = queue_anchor_at(group, group.index(row_id))
        self.queue_pins = preview.pins
        order, moved_line = preview.full_order, preview.line
        if group != full_order:
            order = tuple(self._queue_ids(self._saved_rows(ranked)))
            moved_line = reordered_move_line(line, order)
        updated = self._revise_move_line(moved_line.members, moved_line.kept_runs, moved_line.kept, order)
        new_index = next(index for index, member in enumerate(updated.order()) if member.row_id == row_id)
        return wire.QueueMoved(row_id, updated, old_index + 1, new_index + 1, notice), previous_anchor

    def _drop_beside_remaining_row(self, drop: wire.QueueDrop, seen_revision: str, current: QueueMoveRevision,
                                   row_id: str) -> wire.QueueDrop | QueueAnchor:
        """Put a row dropped beside a row that left after the nearest remaining row above that place (List 944)."""
        order = [member.row_id for member in current.line.order()]
        if drop.neighbor in order and drop.neighbor != row_id:
            return drop
        remaining = set(order) - {row_id}
        seen = next((saved.line for saved in (current, *reversed(self.previous_move_revisions))
                     if saved.line.revision == seen_revision), None)
        seen_order = [member.row_id for member in seen.order()] if seen is not None else []
        if drop.neighbor not in seen_order:
            # A line too old to know keeps the row in its place.
            index = order.index(row_id)
            return wire.QueueDrop(order[index - 1], "after") if index else QueueHeadAnchor()
        above = seen_order[:seen_order.index(drop.neighbor) + int(drop.side == "after")]
        anchor = next((item for item in reversed(above) if item in remaining), None)
        return QueueHeadAnchor() if anchor is None else wire.QueueDrop(anchor, "after")

    def _keeps_move(self, place: WaiterPlace) -> bool:
        """A pending remote start keeps the row in the line until the hold ends."""
        if place.episode in self.reservations or self._replaced(place.run):
            return False
        request = self.placement_requests.get(place.episode)
        if request is None:
            return self._live(place.owner)
        key = self.current_assignments.get(place.episode)
        if key is None:
            return self._placement_waiting(request)
        return (isinstance(self.assignments[key].remote_start_hold, records.RemoteStartHold)
                and self._placement_owner_live(request.owner))

    def _move_unit(self, step_key: str) -> str | approved_moves.ActionRefused:
        """Return the unit of the exact waiting run or kept place of a move (List 408)."""
        for held in self.held_places:
            if records.kept_id(held) == step_key:
                return held.unit
        # The saved place keeps the same key while a live waiter reconnects.
        for place in self.places.values():
            if place.move_id != step_key:
                continue
            # A remote hold keeps the existing move but does not permit a new move.
            if place.episode in self.current_assignments or not self._keeps_move(place):
                break
            identity = place.queue_identity
            unit = identity.get("unit", "")
            session = identity["session_id"]
            if not unit and session:
                unit = gate.queue_unit(unit, session, gate.session_units([session]))
            return "" if unit in (OWNER_NOT_RECORDED, "—") else unit
        return approved_moves.ActionRefused("the run left the queue")

    def _numbered_move_ids(self, order: Sequence[str], step_key: str) -> list[str]:
        """Read the ids that have a place number on the Builds page, in queue order."""
        shown = {member.row_id for member in self.move_line.order()}
        if step_key not in shown:
            # After a restart no line is published yet: number each run that has not started.
            started = {place.move_id for place in self.places.values() if place.episode in self.reservations}
            shown = set(order) - started - self._hidden_speculative_waits() - self._scaler_fallback_waits()
        return [row_id for row_id in order if row_id in shown]

    def _move_to_place(self, step_key: str, to_place: int) -> tuple[int, int] | approved_moves.ActionRefused:
        """Pin one run as a page drag to that place does; return its old and new place (List 408)."""
        full_order = self._full_queue_ids()
        if step_key not in full_order:
            return approved_moves.ActionRefused("the run left the queue")
        if step_key in self.lost_move_ids:
            return approved_moves.ActionRefused("the run lost its start and keeps its place at the head")
        numbered = self._numbered_move_ids(full_order, step_key)
        from_place = numbered.index(step_key) + 1
        # The page keeps the merge test runs and the other runs in two groups; a move stays in its group (List 1670).
        group = self._move_group(full_order, step_key)
        ahead = [row_id for row_id in numbered if row_id != step_key][:to_place - 1]
        neighbor = next((row_id for row_id in reversed(ahead) if row_id in group), None)
        protected = sum(member in self.lost_move_ids for member in group)
        _, self.queue_pins = move_queue_pin(group, self.queue_pins, step_key,
            QueueHeadAnchor() if neighbor is None else QueueRowAnchor(neighbor), protected)
        self.pass_stale = True
        return from_place, self._numbered_move_ids(self._full_queue_ids(), step_key).index(step_key) + 1

    def _apply_action(self, entry: approved_moves.PersonAction, progress: approved_moves.MoveProgress
                      ) -> approved_moves.MoveProgress | approved_moves.ActionRefused:
        """Apply one saved grant, revoke or move (List 408)."""
        action = entry.action
        if isinstance(action, approved_moves.GrantMoves):
            saved_grant = approved_moves.SavedGrant(action, entry.words, entry.actor, entry.written_at)
            return replace(progress, grants={**progress.grants, entry.id: saved_grant})
        if isinstance(action, approved_moves.RevokeGrant):
            saved = progress.grants.get(action.grant)
            if saved is None:
                return approved_moves.ActionRefused(f"no grant {action.grant}")
            if not isinstance(saved.revoked_at, approved_moves.NotRevoked):
                return approved_moves.ActionRefused("the grant was revoked")
            return replace(progress, grants={**progress.grants, action.grant: replace(saved, revoked_at=entry.written_at)})
        unit = self._move_unit(action.step_key)
        if isinstance(unit, approved_moves.ActionRefused):
            return unit
        grants, words = progress.grants, entry.words
        if isinstance(action.approval, approved_moves.GrantApproval):
            grant = action.approval.grant
            saved = grants.get(grant)
            if saved is None:
                return approved_moves.ActionRefused(f"no grant {grant}")
            if refusal := approved_moves.grant_refusal(saved, entry.agent, unit, entry.written_at):
                return approved_moves.ActionRefused(refusal)
            # One use of the grant is spent in the same state change that applies the move.
            grants, words = {**grants, grant: replace(saved, used=saved.used + 1)}, saved.words
        elif not words.strip():
            return approved_moves.ActionRefused("the move has no words of nate")
        places = self._move_to_place(action.step_key, action.to_place)
        if isinstance(places, approved_moves.ActionRefused):
            return places
        from_place, to_place = places
        # A new move of the same run replaces its earlier move.
        move = approved_moves.AppliedMove(entry.id, unit, entry.actor, entry.agent, words, action.approval,
                                          action.from_place or from_place, entry.written_at, to_place)
        return replace(progress, moves={**progress.moves, action.step_key: move}, grants=grants)

    def _prune_moves(self) -> None:
        """End moves and refusals in the state write that removes the run or starts it."""
        tracked = self.moves.moves.keys() | {item.step_key for item in self.moves.refusals}
        waiting = {place.move_id for place in self.places.values()
                   if place.move_id in tracked and self._keeps_move(place)}
        waiting.update(records.kept_id(place) for place in self.held_places)
        refusals = tuple(item for item in self.moves.refusals if item.step_key and item.step_key in waiting)
        if not self.moves.moves.keys() <= waiting or len(refusals) != len(self.moves.refusals):
            self.moves = replace(self.moves, refusals=refusals,
                moves={key: move for key, move in self.moves.moves.items() if key in waiting})

    def _apply_moves(self) -> None:
        """Apply each new move record in order (List 408)."""
        for offset, entry in approved_moves.pending_actions(self.state_dir, self.moves.offset):
            progress = replace(self.moves, offset=offset)
            result = self._apply_action(entry, progress)
            if isinstance(result, approved_moves.ActionRefused):
                if isinstance(entry.action, approved_moves.MoveRun):
                    refused = approved_moves.ActionNotApplied(entry.id, entry.unit, entry.actor, result.reason,
                                                              entry.action.step_key)
                    progress = replace(progress, refusals=(*progress.refusals, refused))
                self.moves = progress
            else:
                self.moves = replace(result, refusals=tuple(
                    refusal for refusal in result.refusals if refusal.actor != entry.actor))
            self.persist()

    def _mutation_reply(self, key: str, reply: wire.Ok | wire.Refused | wire.QueueMoveConflict,
                        reservation: str = "") -> list[wire.Reply]:
        live = any(record.reservation_id == reservation for record in self.reservations.values())
        self.ledger[key] = ReplayEntry(reply, LiveGrant() if live else self.clock.now(), reservation)
        self.persist()
        return [reply]

    def _deliver(self, waiting: WaitingAdmission, reply: wire.Reply) -> None:
        if isinstance(waiting.request, ServiceEstimatedAdmission):
            reply = self._runner_reply(reply)
        episode = waiting.request.episode
        if episode in self._pending_replies:
            self._pending_replies[episode].append(reply)
        if isinstance(waiting.connection, Connection):
            self._send(waiting.connection, reply)

    def _remove_waiter(self, waiting: WaitingAdmission | None,
                       reply: wire.Reply | NoWaitReply = NO_WAIT_REPLY, *,
                       claim_disposition: WaiterClaimDisposition = WaiterClaimDisposition.RELEASE) -> None:
        if waiting is None:
            return
        episode = waiting.request.episode
        del self.waiters[episode]
        if claim_disposition is WaiterClaimDisposition.RETURN and episode not in self.current_assignments:
            self._free_claim(records.waiter_owner(waiting.row))
        elif claim_disposition is not WaiterClaimDisposition.TRANSFER:
            claim = waiting.continuation_claim
            if isinstance(claim, records.ContinuationSlot) and self.slots.get(claim.slot.reservation) is claim:
                self._return_slot(claim.slot.reservation)
        if not isinstance(reply, NoWaitReply):
            self._deliver(waiting, reply)
        elif isinstance(waiting.connection, Connection):
            self._close_connection(waiting.connection)

    def _send(self, connection: Connection, reply: wire.Reply) -> None:
        if self.stopped or connection.finished:
            return
        connection.sending += self.reply_bytes(reply, version=connection.version)
        connection.finished = not (isinstance(reply, (wire.Wait, wire.BuildHistoryReply))
                                   or isinstance(reply, wire.Ok) and connection.parent_gate is not None)
        if connection.finished:
            self._drop_deferred_requests(connection)
        self.epoll.modify(connection.socket.fileno(), select.EPOLLOUT if connection.finished
                          else select.EPOLLIN | select.EPOLLOUT)

    def _needs_mac_linux_state(self, request: wire.PlacementRequest) -> bool:
        return isinstance(self.mac_linux_state, MacLinuxStateUnavailable) and any(
            is_mac_linux_guest(candidate.destination) and isinstance(candidate.eligibility, placement.AllowedHost)
            for candidate in request.constraints.candidates)

    def _prepare_mac_linux_state(self) -> MacLinuxStateReady | MacLinuxStateUnavailable:
        root: Path | None = None
        try:
            root = target_config.build_targets_state_root()
            self.writes.require(root)
            target_config.provision_mac_linux_state_root(root)
        except (OSError, RuntimeError) as error:
            path = root if root is not None else os.environ.get("BUILD_TARGETS_STATE_DIR") or "~/.local/state/build-targets"
            detail = " ".join(str(error).splitlines())
            return MacLinuxStateUnavailable(f"Cannot prepare the Mac Linux state root {path}: {detail}. "
                                            + "Run build_targets.py setup-mac-linux on natedev.")
        return MacLinuxStateReady(root)

    def start(self) -> None:
        self.writes.require(self.socket_path)
        if not isinstance(self.listener, NoConnection):
            return
        inherited = int(os.environ.get("LISTEN_FDS") or "0")
        if inherited and int(os.environ.get("LISTEN_PID", str(os.getpid()))) == os.getpid():
            listener = socket.socket(fileno=LISTEN_FD)
            self.inherited_listener = True
        else:
            self.socket_path.parent.mkdir(parents=True, exist_ok=True)
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            if self.socket_path.exists():
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                    probe.setblocking(False)
                    try:
                        probe.connect(str(self.socket_path))
                    except OSError as error:
                        if error.errno not in (errno.ECONNREFUSED, errno.ENOENT):
                            listener.close()
                            raise RuntimeError(f"cannot establish whether admission socket is live: {error}") from error
                    else:
                        listener.close()
                        raise RuntimeError(f"admission server already listening at {self.socket_path}")
                self.socket_path.unlink(missing_ok=True)
            previous_umask = os.umask(0o177)
            try:
                listener.bind(str(self.socket_path))
            except BaseException:
                listener.close()
                raise
            finally:
                _ = os.umask(previous_umask)
            listener.listen()
        listener.setblocking(False)
        self.listener = listener
        self.epoll.register(listener.fileno(), select.EPOLLIN)
        self.mac_linux_state = self._prepare_mac_linux_state()
        if isinstance(self.mac_linux_state, MacLinuxStateUnavailable):
            print(f"memory admission: {self.mac_linux_state.reason}", file=sys.stderr)
        else:
            print(f"memory admission: Mac Linux state root ready at {self.mac_linux_state.root}", file=sys.stderr)
        self.listener_started_at = self.clock.monotonic()
        if self.next_source_check == float("inf"):
            first_check = "after the first usable configuration"
        else:
            first_check = f"at monotonic {self.next_source_check:.3f}"
        print(f"memory admission: source watch checks {len(self.sources)} paths first {first_check}", file=sys.stderr)
        revision = loaded_git_revision(self.source_root)
        _notify("READY=1")
        if os.environ.pop(ADMISSION_SOURCE_RELOAD, ""):
            version = admission_code.reload_source_version(self.source_root)
            print(f"memory admission: reload ready, source hash {version or 'unavailable'}",
                  file=sys.stderr, flush=True)
        print(f"memory admission: ready with git revision {revision}", file=sys.stderr)

    def _drop_deferred_requests(self, connection: Connection) -> None:
        self.deferred_requests = [pending for pending in self.deferred_requests
                                  if pending.connection is not connection]
        self.parked_placements = [item for item in self.parked_placements if item.connection is not connection]
        self.drained_placements = [item for item in self.drained_placements if item.connection is not connection]

    def _disconnect(self, connection: Connection) -> None:
        if self.stopped:
            return
        detached = self._detach_admission(connection)
        self._close_connection(connection)
        if detached:
            _ = self._pass_when_open(self._take_configuration())

    def _close_connection(self, connection: Connection) -> None:
        self._drop_deferred_requests(connection)
        descriptor = connection.socket.fileno()
        if self.connections.get(descriptor) is not connection:
            return
        self.epoll.unregister(descriptor)
        del self.connections[descriptor]
        connection.socket.close()
        if connection.parent_gate is not None:
            self._schedule_pass()

    def _refuse_missing_lanes(self, configuration: gate.UsableAdmissionConfiguration) -> None:
        """End waits for lanes that the registry does not name, and natedev-only waits for a natedev lane of 0."""
        limits = configuration.config.policy.repository_runs
        cloud_lane = configuration.cloud_gate_lane
        refused = False
        for episode, waiting in tuple(self.waiters.items()):
            if episode in self.placement_requests:
                continue
            cloud = isinstance(waiting.request, wire.AdmitRequest) and isinstance(waiting.request.place, wire.CloudPlace)
            repository_name = waiting.row.get("repository_name", "")
            if cloud:
                if not isinstance(cloud_lane, target_config.MissingLane):
                    continue
                missing = cloud_lane
            elif gate.can_use_natedev(waiting.row) and limits.missing_local_lane(repository_name):
                missing = target_config.MissingLane(target_config.lane_key("natedev", repository_name))
            elif gate.natedev_only(waiting.row) and limits.closed_local_lane(repository_name):
                # A step with no other place never starts in a lane of 0, so it ends at once (List 2754).
                self._end_admission_wait(waiting, wire.Refused(
                    f"the {target_config.lane_repository_name(repository_name)} lane on natedev is 0"))
                refused = True
                continue
            else:
                continue
            self._end_admission_wait(waiting, wire.Refused(missing.reason(local=not cloud)))
            refused = True
        if isinstance(cloud_lane, target_config.MissingLane) and self.pending_cloud_groups:
            self.pending_cloud_groups.clear()
            refused = True
        if refused:
            self._prune_watches()

    def _end_admission_wait(self, waiting: WaitingAdmission, reply: wire.Refused | NoWaitReply) -> None:
        self._record_left(waiting.request.episode, gate.queue_life_identity(waiting.row), "cancelled",
                          isinstance(waiting.landing, LandingTest))
        self._end_move(waiting)
        _ = self.places.pop(_place_key(waiting.request.owner, waiting.row["since"]), None)
        self._remove_waiter(waiting, reply, claim_disposition=WaiterClaimDisposition.RETURN)

    def _detach_admission(self, connection: Connection, reply: wire.Refused | NoWaitReply = NO_WAIT_REPLY) -> bool:
        """End this connection's eligibility before a later pass can grant it."""
        changed = False
        for waiting in tuple(self.waiters.values()):
            if waiting.connection is connection:
                self._end_admission_wait(waiting, reply)
                changed = True
        if changed:
            self._schedule_pass()
            try:
                self.persist()
            except OSError as error:
                # The caller of a request that a full disk stopped comes here. The scheduled pass writes the state again.
                print(f"memory admission: state write waits for the next pass: {error}", file=sys.stderr)
        return changed

    def _refuse_connection(self, connection: Connection, reason: str) -> None:
        if self.stopped:
            return
        self._drop_deferred_requests(connection)
        connection.received = b""
        connection.sending = b""
        reply = wire.Refused(reason)
        if not self._detach_admission(connection, reply):
            self._send(connection, reply)

    def _record_caller_version(self, request: wire.Request, connection: Connection,
                               *, persist_change: bool = True) -> None:
        if not isinstance(request, wire.CallerCode) or not request.code_version:
            return
        pid = connection.credentials.pid
        if isinstance(self.system_reader, NoSystemReader):
            identity = self.proc.owner_start(pid)
        else:
            process = self.system_reader.latest.processes.get(pid)
            identity = LiveOwnerIdentity(process.start) if process is not None else OwnerProcessGone()
        if isinstance(identity, LiveOwnerIdentity):
            caller = records.run_owner(pid, identity.start_time)
            if isinstance(request, wire.PlacementRequest) and self.caller_versions.get(caller) == request.code_version:
                return
            self.caller_versions[caller] = request.code_version
            if persist_change:
                self.persist()

    def _refuse_oversized_request(self, limit: int) -> None:
        config = (self.configuration if isinstance(self.pending_configuration, NoPass)
                  else self.pending_configuration)
        if isinstance(self.last_usable_configuration, NoPass) and isinstance(config, gate.UnusableAdmissionConfiguration):
            if self._reload_for_unusable_configuration(config):
                return
            raise ValueError(config.reason)
        raise ValueError(f"admission request exceeds {limit} bytes")

    def _read_request(self, connection: Connection) -> None:
        last = self.last_usable_configuration
        request_limit = last.request_max_bytes if isinstance(last, records.MemoryConfig) else wire.CLEANUP_REQUEST_MAX_BYTES
        limit = max(request_limit, wire.CLEANUP_REQUEST_MAX_BYTES)
        if len(connection.received) > limit:
            return self._refuse_oversized_request(limit)
        while not connection.finished:
            chunk = connection.socket.recv(min(65536, limit + 1 - len(connection.received)))
            if not chunk:
                self._disconnect(connection)
                return
            connection.received += chunk
            if len(connection.received) > limit:
                return self._refuse_oversized_request(limit)
            if b"\n" in connection.received:
                line, _, tail = connection.received.partition(b"\n")
                if tail:
                    raise ValueError("one request per connection")
                connection.version, request = wire.parse_request_envelope(line)
                cleanup = isinstance(request, (wire.ReleaseRequest, wire.TokenWaitRequest))
                if len(line) + 1 > (wire.CLEANUP_REQUEST_MAX_BYTES if cleanup else request_limit):
                    return self._refuse_oversized_request(limit)
                if not isinstance(request, wire.BuildHistoryRequest):
                    if not (isinstance(connection.request, NoRequest) or _refreshes(connection.request, request)):
                        raise ValueError("one request for admission per connection")
                    connection.request = request
                if isinstance(request, wire.PlacementRequest):
                    connection.placement_request_digest = hashlib.sha256(line).digest()
                connection.received = b""
                if (not isinstance(self.system_reader, NoSystemReader)
                        and isinstance(request, (wire.AdmitRequest, wire.ServiceEstimateRequest, wire.LaunchRequest))
                        and ((process := self.system_reader.latest.processes.get(request.owner.pid)) is None
                             or process.start != request.owner.start_time)):
                    self.deferred_requests.append(DeferredOwnerRequest(request, connection, self.clock.monotonic()))
                    self.system_reader.request_read()
                    return
                if self.receiving_requests and isinstance(request, wire.PlacementRequest):
                    self.drained_placements.append(ParkedPlacement(request, connection))
                    return
                replies = self.handle_request(request, connection)
                # Admission replies were delivered as part of the pass.
                for reply in replies:
                    if isinstance(request, wire.BuildHistoryRequest) or not connection.sending:
                        self._send(connection, reply)
                return
            if len(connection.received) > request_limit and wire.noncleanup_request_started(connection.received):
                raise ValueError(f"admission request exceeds {request_limit} bytes")

    def _connection_event(self, connection: Connection, events: int) -> None:
        if self.stopped:
            return
        try:
            if events & select.EPOLLIN and not connection.finished:
                self._read_request(connection)
                if self.stopped or connection.socket.fileno() < 0:
                    return
            # Send the reply before a later admission pass can delay it.
            if connection.sending and events & (select.EPOLLIN | select.EPOLLOUT):
                sent = connection.socket.send(connection.sending)
                connection.sending = connection.sending[sent:]
                if not connection.sending:
                    if connection.finished:
                        self._disconnect(connection)
                    else:
                        self.epoll.modify(connection.socket.fileno(), select.EPOLLIN)
            if events & (select.EPOLLHUP | select.EPOLLERR) and connection.socket.fileno() >= 0:
                self._disconnect(connection)
        except BlockingIOError:
            pass
        except (ValueError, TypeError) as error:
            self._refuse_connection(connection, str(error))
        except (BrokenPipeError, ConnectionResetError):
            self._disconnect(connection)
        except OSError as error:
            self._refuse_failed_request(connection, error)

    def _refuse_failed_request(self, connection: Connection, error: OSError) -> None:
        """Refuse one request that a failed write (a full disk) stopped. The service keeps serving the others.

        The state stays in memory. The saved encodings did not change, so the next pass writes it again.
        """
        print(f"memory admission: request refused: {error}", file=sys.stderr)
        self._refuse_connection(connection, f"admission could not finish the request: {error}")

    def _source_paths(self) -> set[Path]:
        paths: set[Path] = set()
        for module in list(sys.modules.values()):
            filename = cast(object, getattr(module, "__file__", None))
            if isinstance(filename, str):
                path = Path(filename).resolve()
                if path.suffix == admission_code.RELOAD_SOURCE_SUFFIX and path_within(path, self.source_root):
                    paths.add(path)
        return paths

    @staticmethod
    def _stamp(path: Path) -> tuple[int, int] | SourceMissing:
        try:
            stat = path.stat()
            return stat.st_ino, stat.st_mtime_ns
        except FileNotFoundError:
            return SourceMissing()

    def _record_source_changes(self) -> bool:
        if len(sys.modules) != self.source_module_count:
            # Watch modules from the first check after they load.
            self.source_module_count = len(sys.modules)
            for path in self._source_paths() - self.sources.keys():
                self.sources[path] = self._stamp(path)
        current = {path: self._stamp(path) for path in self.sources}
        changed_paths = sorted(path for path, stamp in current.items() if self.sources[path] != stamp)
        if not changed_paths:
            return False
        self.changed_sources.update(changed_paths)
        changed = ", ".join(map(str, changed_paths))
        now = self.clock.monotonic()
        print(f"memory admission: source watch detected changes at monotonic {now:.3f} in {changed}",
              file=sys.stderr)
        self.sources = current
        self.source_change_at = now
        return True

    def _stop_for_source_change(self, *, configuration_unusable: bool = False) -> None:
        self.reload_cause = "for changed source " + ", ".join(str(path) for path in sorted(self.changed_sources))
        timing = ("without waiting for changes to settle because the configuration is unusable"
                  if configuration_unusable else "after the changes settled")
        self._stop_to_reload(lambda action: f"source watch will {action} {timing}")

    def _stop_to_reload(self, line: Callable[[str], str]) -> None:
        """Save the state and stop; under systemd the process then runs the new code with the same socket."""
        self.persist(before_reload=True)
        self.replace_in_place = self.inherited_listener
        action = "reload" if self.replace_in_place else "stop"
        print("memory admission: " + line(action), file=sys.stderr)
        _notify(f"RELOADING=1\nMONOTONIC_USEC={time.monotonic_ns() // 1000}" if self.replace_in_place
                else "STOPPING=1")
        self.stopped = True

    def _request_reload(self, request: wire.ServiceReloadRequest,
                        connection: Connection | NoConnection) -> wire.Ok | wire.Refused:
        """Accept a reload from a producer or a showrunner; the reload starts after the Ok is sent (List 1066)."""
        words = request.words.strip()
        if not words:
            return wire.Refused("a reload needs the reason in words; the service did not reload")
        try:
            row = staff.local_snapshot().by_member_reference(request.session)
        except staff.StaffUnreadable as error:
            return wire.Refused(f"the staff record cannot be read, so the service did not reload: {error}")
        if row is None or row.kind not in RELOAD_ROLES:
            return wire.Refused(RELOAD_REFUSAL)
        print(f"memory admission: reload requested by {row.name} ({row.id}): {words}", file=sys.stderr, flush=True)
        self.pending_reload = PendingReload(connection, row.name, words)
        return wire.Ok()

    def _start_requested_reload(self) -> None:
        """Stop for the reload once the caller's connection has its Ok or is gone."""
        pending = self.pending_reload
        if not isinstance(pending, PendingReload):
            return
        connection = pending.connection
        if (isinstance(connection, Connection) and connection.socket.fileno() >= 0
                and self.connections.get(connection.socket.fileno()) is connection):
            return
        self.pending_reload = NoPendingReload()
        self.reload_cause = f"requested by {pending.actor}: {pending.words}"
        self._stop_to_reload(lambda action: f"will {action} as {pending.actor} requested")

    def _reload_for_unusable_configuration(self,
            configuration: gate.UsableAdmissionConfiguration | gate.UnusableAdmissionConfiguration) -> bool:
        if not isinstance(configuration, gate.UnusableAdmissionConfiguration):
            return False
        _ = self._record_source_changes()
        if not self.changed_sources:
            return False
        self._stop_for_source_change(configuration_unusable=True)
        return True

    def _check_sources(self) -> None:
        self._retry_failed_source_alerts()
        configuration = self.last_usable_configuration
        changed = self._record_source_changes()
        now = self.clock.monotonic()
        if (not changed and isinstance(configuration, records.MemoryConfig)
                and not isinstance(self.source_change_at, SourcesUnchanged)
                and now - self.source_change_at >= configuration.source_settle_seconds):
            self._stop_for_source_change()
        self.next_source_check = (now + configuration.source_check_seconds
                                  if isinstance(configuration, records.MemoryConfig) else float("inf"))

    def _arm_config_watch(self) -> None:
        old = self.config_watch
        for parent in self.config_path.parents:
            try:
                if not parent.is_dir():
                    continue
                identity = parent.stat()
                watch = inotify.add_watch(self.config_events, parent)
            except OSError:
                continue
            self.config_watch = watch
            self.config_parent = parent
            self.config_parent_identity = identity.st_dev, identity.st_ino
            paths = (self.config_path, self.config_path.with_name("build_targets.conf"))
            self.config_event_names = frozenset(path.relative_to(parent).parts[0] for path in paths)
            self.next_config_watch_retry = float("inf")
            if old >= 0 and old != watch:
                inotify.remove_watch(self.config_events, old)
            return
        if old >= 0:
            covers_path = False
            try:
                identity = self.config_parent.stat()
                covers_path = (identity.st_dev, identity.st_ino) == self.config_parent_identity
            except OSError:
                pass
            if not covers_path:
                inotify.remove_watch(self.config_events, old)
                self.config_watch = -1
        interval = (self.last_usable_configuration.source_check_seconds
                    if isinstance(self.last_usable_configuration, records.MemoryConfig)
                    else wire.PROTOCOL_CLEANUP_TIMING.reconnect_seconds)
        self.next_config_watch_retry = self.clock.monotonic() + interval
        if self.next_config_watch_retry < self.next_pass:
            self.next_pass = self.next_config_watch_retry
            self.timer_pass = False

    def _configuration_changed(self) -> bool:
        changed = False
        registry_changed = False
        registry_name = self.config_path.with_name("build_targets.conf").relative_to(self.config_parent).parts[0]
        for event in inotify.events(self.config_events):
            if event.mask & inotify.IN_Q_OVERFLOW:
                changed = registry_changed = True
            elif event.watch == self.config_watch:
                changed |= (not event.name or event.name in self.config_event_names)
                registry_changed |= (not event.name or event.name == registry_name)
                if event.mask & inotify.WATCH_REMOVED:
                    changed = registry_changed = True
                    inotify.remove_watch(self.config_events, self.config_watch)
                    self.config_watch = -1
        if registry_changed:
            self._observe_mac_switch()
        if changed:
            self.pending_configuration = NoPass()
            self.configuration_stale = True
            self._schedule_pass()
            self._arm_config_watch()
        return changed

    def _check_outage_alert(self) -> None:
        configuration = self.last_usable_configuration
        if (not self.outage_alert_needs_clear or not isinstance(configuration, records.MemoryConfig)
                or self.clock.monotonic() - self.listener_started_at < configuration.silence_seconds):
            return
        try:
            self.outage_alert_needs_clear = not outage_alerts.clear("build-admission", self.clock.now())
            if self.outage_alert_needs_clear:
                print("memory admission: cannot clear outage alert; will retry", file=sys.stderr)
        except (OSError, ValueError) as error:
            print(f"memory admission: cannot clear outage alert: {error}", file=sys.stderr)

    def run_once(self, timeout: float = 0) -> None:
        self._start_requested_reload()
        if self.stopped:
            return
        self.start()
        now = self.clock.monotonic()
        # While steps wait, the effective pass interval is the larger of the waiting interval and the minimum pass gap.
        due = max(self._pass_due_at(), self._pass_allowed_at())
        interval = self._snapshot_interval()
        delay = min(timeout, max(0, min(due, self.next_source_check, self.next_config_watch_retry,
                                        self.view_file.due_at(interval), self.queue_file.due_at(interval)) - now))
        ready = self.epoll.poll(-1 if delay == float("inf") else delay)
        connections = {descriptor: ConnectionReadiness(connection, events) for descriptor, events in ready
                       if (connection := self.connections.get(descriptor)) is not None}
        watches = {descriptor: watch for descriptor, _events in ready
                   if (watch := self.watchers.get(descriptor)) is not None}
        # A due pass can find journal changes and expired holds without a reader event.
        if self.clock.monotonic() >= due:
            self.input_event_count += 1
        if any(descriptor == self.alert_events for descriptor, _events in ready):
            _ = os.eventfd_read(self.alert_events)
            if any(job.future is not None and job.future.done() for job in self.source_alert_jobs):
                self.persist()
        if any(descriptor == self.reading_events for descriptor, _events in ready):
            _ = os.eventfd_read(self.reading_events)
            self._schedule_pass()
            self._refresh_host_observations()
            if not isinstance(self.system_reader, NoSystemReader):
                self.system_reader.raise_failure()
            deferred, self.deferred_requests = self.deferred_requests, []
            for pending in deferred:
                connection = pending.connection
                if not connection.finished and self.connections.get(connection.socket.fileno()) is connection:
                    if (not isinstance(self.system_reader, NoSystemReader)
                            and self.system_reader.latest.started_monotonic < pending.arrived_monotonic):
                        self.deferred_requests.append(pending)
                        continue
                    try:
                        replies = self.handle_request(pending.request, connection)
                    except OSError as error:
                        self._refuse_failed_request(connection, error)
                        replies = []
                    for reply in replies:
                        if not connection.sending:
                            self._send(connection, reply)
                    if self.stopped:
                        return
                    _notify("WATCHDOG=1")
        configuration_changed = (any(descriptor == self.config_events for descriptor, _events in ready)
                                 and self._configuration_changed())
        if self.clock.monotonic() >= self.next_config_watch_retry:
            self._arm_config_watch()
            configuration_changed = True
        if configuration_changed:
            self.pending_configuration = self._read_configuration()
            self.configuration_stale = False
            self._schedule_pass()
        # These events can change placement after the loop reads ready requests.
        if watches:
            self.input_event_count += 1
        # Drain ready requests before any expiry pass, including requests queued
        # on a connection accepted this turn. A silent peer cannot delay expiry.
        listener_ready = (not isinstance(self.listener, NoConnection)
                          and any(descriptor == self.listener.fileno() for descriptor, _events in ready))
        self.receiving_requests = True
        try:
            self._receive_requests(connections, listener_ready)
        finally:
            self.receiving_requests = False
        if self.stopped:
            return
        self._handle_drained_placements()
        if self.stopped:
            return
        for descriptor, events in ready:
            connection_ready = connections.get(descriptor)
            watch = watches.get(descriptor)
            if connection_ready is not None and self.connections.get(descriptor) is connection_ready.connection:
                self._connection_event(connection_ready.connection, events & ~select.EPOLLIN)
                if self.stopped:
                    return
            elif watch is not None and self.watchers.get(descriptor) is watch:
                # A pass runs at once only when the event ended a run or removed a waiter or a place (L2074).
                ended = True
                if isinstance(watch, ScopeWatch):
                    try:
                        _ = os.lseek(descriptor, 0, os.SEEK_SET)
                        ended = b"populated 0" in os.read(descriptor, 4096)
                    except OSError as error:
                        if error.errno not in (errno.ENODEV, errno.ENOENT):
                            raise
                        self._unwatch(descriptor)
                else:
                    self._unwatch(descriptor)
                    ended = watch.owner in self._watch_owners()
                owner_exit = watch if isinstance(watch, OwnerWatch) else None
                kept = (len(self.places), len(self.waiters))
                self._prune_places(owner_exit)
                for waiting in tuple(self.waiters.values()):
                    owner = waiting.request.owner
                    if (owner_exit is not None and owner_exit.owner == owner) or not self._live(owner):
                        self._remove_waiter(waiting, claim_disposition=WaiterClaimDisposition.RETURN)
                self._prune_watches()
                if ended or kept != (len(self.places), len(self.waiters)):
                    self._schedule_pass()
        if not self.stopped and self.clock.monotonic() >= self._pass_due_at() and self._pass_gap_open():
            try:
                _ = self.run_pass()
            except OSError as error:
                # The state stays in memory. The saved encodings did not change, so the next pass writes it again.
                print(f"memory admission: pass did not finish; the state stays in memory: {error}", file=sys.stderr)
                self._schedule_pass()
        if self.stopped:
            return
        self._write_when_due(self.view_file)
        self._write_when_due(self.queue_file)
        if self.clock.monotonic() >= self.next_source_check:
            self._check_sources()
        if not self.stopped:
            self._check_outage_alert()
            _notify("WATCHDOG=1")

    def _handle_drained_placements(self) -> None:
        """Handle the placement requests of the drain: the last one runs the pass, and the pass answers the others."""
        drained, self.drained_placements = self.drained_placements, []
        drained = [item for item in drained if not item.connection.finished
                   and self.connections.get(item.connection.socket.fileno()) is item.connection]
        for index, item in enumerate(drained):
            self.park_placements = index < len(drained) - 1
            try:
                replies = self.handle_request(item.request, item.connection)
            finally:
                self.park_placements = False
            for reply in replies:
                if not item.connection.sending:
                    self._send(item.connection, reply)
            if self.stopped:
                return

    def _receive_requests(self, ready: dict[int, ConnectionReadiness], listener_ready: bool) -> None:
        readable = [(descriptor, connection) for descriptor, connection in self.connections.items()
                    if (event := ready.get(descriptor)) is not None and event.connection is connection
                    and event.events & select.EPOLLIN]
        if listener_ready and not isinstance(self.listener, NoConnection):
            while True:
                try:
                    client = self.listener.accept()[0]
                except BlockingIOError:
                    break
                client.setblocking(False)
                descriptor = client.fileno()
                connection = Connection(client)
                self.connections[descriptor] = connection
                self.epoll.register(descriptor, select.EPOLLIN)
                readable.append((descriptor, connection))
        # A burst of slow requests must not hold the loop past the watchdog: the rest stay
        # ready in the level-triggered epoll for the next turn (builds 20:11 outage).
        turn_ends = self.clock.monotonic() + half_watchdog_seconds()
        for descriptor, connection in readable:
            if self.clock.monotonic() >= turn_ends:
                return
            if self.connections.get(descriptor) is connection and not connection.finished:
                self._connection_event(connection, select.EPOLLIN)
                if self.stopped:
                    return
                _notify("WATCHDOG=1")

    def start_reader(self) -> None:
        """Start the reader when a usable configuration exists."""
        self.reader_requested = True
        if isinstance(self.system_reader, NoSystemReader) and isinstance(self.last_usable_configuration, records.MemoryConfig):
            plan = self._reading_plan(self.last_usable_configuration)
            initial = self.system_evidence
            if not isinstance(initial, SystemEvidence):
                initial = read_system(plan, self.readings, self.proc, self.clock)
            if isinstance(self.trace_policy, memory_trace.MemoryTracePolicy):
                restored = (memory_trace.RestoredLocalTrace(record.reservation_id, reservation_row(record), record.trace_sampling)
                            for record in plan.reservations if record.sidecar and record.need >= 0)
                traces = memory_trace.TraceCapture(memory_trace.TraceStore(self.state_dir / "memory_traces", self.trace_policy),
                    self.progress_captures.root, self.boot_id, self.clock, proc=self.proc.path, restored=restored)
            else:
                traces = self.trace_policy
            self.system_reader = OperatingSystemReader(plan, initial, self.readings, self.proc, self.clock,
                                                       self.reading_events, traces=traces)
            for episode, key in self.current_assignments.items():
                saved = self.assignments.get(key)
                request = self.placement_requests.get(episode)
                if (saved is not None and request is not None and isinstance(saved.state, placement.CurrentAssignment)
                        and isinstance(saved.terminal_report, placement.NoTerminalReport)):
                    self._start_remote_trace(saved, request, resumed=True)
            for descriptor, watch in list(self.watchers.items()):
                if isinstance(watch, ScopeWatch):
                    self._unwatch(descriptor)

    def serve_forever(self) -> None:
        self.start()
        self.start_reader()
        timeout = half_watchdog_seconds()
        while not self.stopped:
            self.run_once(timeout)

    def close(self) -> None:
        with self.mac_recovery_lock:
            if self.closed:
                return
            self.capture_launch_gate.close()
            self.closed = True
            recoveries = tuple(self.mac_disk_recoveries.values())
            berth_install = self.mac_berth_install
        self.stopped = True
        # The last state reaches the files before a stop or a reload.
        for snapshot in (self.view_file, self.queue_file):
            snapshot.write(self.clock.monotonic())
        self.alerts.close()
        if self.stack_sampler is not None:
            self.stack_sampler.close()
        for worker in self.host_targets.values():
            worker.close()
        self.scaler_reader.close()
        for recovery in recoveries:
            recovery.controller.close_captures()
        # A hung Mac or local worker must not block the reload past the systemd watchdog (List 1066).
        # The threads are daemon threads, so the exec or the exit ends a thread that is still alive.
        joins = [recovery.thread for recovery in recoveries]
        if self.alerts.thread is not None:
            # A ledger or action write that runs at close ends before close returns.
            joins.append(self.alerts.thread)
        for watch in self.mac_off_watches.values():
            if watch.probe is not None:
                watch.probe.controller.close_captures()
                joins.append(watch.probe.thread)
        if berth_install is not None:
            berth_install.controller.close_captures()
            joins.append(berth_install.thread)
        joins.extend(worker.thread for worker in self.host_targets.values()
                     # Other SSH and scaler workers can wait on locks outside this service.
                     if worker.key.destination.provider in ("local", "mac") or is_mac_linux_guest(worker.key.destination))
        _join_within_watchdog(joins)
        if not isinstance(self.system_reader, NoSystemReader):
            self.system_reader.close()
        self.reading_alert_send.finish()
        self.settlement_alert_send.finish()
        self.source_alert_send.finish()
        self.no_client_alert_send.finish()
        self.pin_end_alert_send.finish()
        self.mac_return_alert_send.finish()
        os.close(self.reading_events)
        os.close(self.config_events)
        os.close(self.alert_events)
        self.deferred_requests.clear()
        self.parked_placements.clear()
        self.drained_placements.clear()
        for connection in tuple(self.connections.values()):
            self._close_connection(connection)
        for descriptor in self.watchers:
            os.close(descriptor)
        self.watchers.clear()
        if not isinstance(self.listener, NoConnection):
            if self.replace_in_place:
                # The descriptor stays open for the replacement process.
                _ = self.listener.detach()
            else:
                self.listener.close()
                if not os.environ.get("LISTEN_FDS"):
                    self.socket_path.unlink(missing_ok=True)
        self.epoll.close()


def half_watchdog_seconds() -> float:
    """Half the systemd watchdog interval, the longest the loop may go without a ping; no watchdog has no limit."""
    watchdog = int(os.environ.get("WATCHDOG_USEC", "0"))
    return watchdog / 2_000_000 if watchdog > 0 else math.inf


def _join_within_watchdog(threads: Sequence[threading.Thread]) -> None:
    """Join each thread by one shared deadline of half the watchdog interval; without a watchdog, wait for each."""
    deadline = time.monotonic() + half_watchdog_seconds()
    for thread in threads:
        thread.join(None if math.isinf(deadline) else max(0.0, deadline - time.monotonic()))
        if thread.is_alive():
            print(f"memory admission: {thread.name} did not end within half the watchdog interval; close continues",
                  file=sys.stderr, flush=True)


# These scripts retain admission functions for the lifetime of their process.
ADMISSION_CALLERS = {
    "verify.sh": "direct/verify.sh",
    "invoke.sh": "lint/invoke.sh",
    "pre-tool-use-brp-launch-gate.sh": "hooks/pre-tool-use-brp-launch-gate.sh",
    "gate.py": "production/gate.py",
    "admission_client.py": "build_queue/admission_client.py",
    "queue_place.py": "build_queue/queue_place.py",
    "offload.py": "mac_test/offload.py",
    "copy_watch.py": "mac_test/copy_watch.py",
}

def _missing_item_refusal(item: records.ItemRecord | None) -> wire.Refused | None:
    if item is not None and item.item:
        return None
    from scripts.copies import copies

    try:
        _ = copies.unresolved_job_item(warn=False)
    except copies.CopyError as error:
        return wire.Refused(str(error))
    except conf.Unusable:
        # The configuration reader already reported the failure.
        pass
    return None


def saved_guest_attempts(directory: Path) -> tuple[SavedGuestAttempt, ...]:
    """Read all saved Mac Linux attempts and whether each holds the guest slot."""
    from scripts.build_targets.mac_linux import SavedGuestAttempt

    return tuple(SavedGuestAttempt(attempt=row, holds_slot=_holds_consumed_guest_slot(row))
                 for row in admission_state.read_state(directory).assignments.values()
                 if is_mac_linux_guest(row.assignment.destination))


def saved_guest_slots(directory: Path) -> tuple[tuple[float, str], ...]:
    """Read the consume time and name of each slot that still holds the guest."""
    from scripts.build_targets.mac_linux import guest_row_id

    saved = admission_state.read_state(directory)
    slots: list[tuple[float, str]] = []
    for row in saved.assignments.values():
        if _holds_consumed_guest_slot(row) and isinstance(permission := row.permission, placement.PermissionConsumed):
            assignment = row.assignment
            key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
            name = _guest_slot_name(assignment, saved.placement_requests.get(assignment.episode))
            slots.append((permission.consumed_at, f"{name} [{guest_row_id(key)}]"))
    return tuple(slots)


def state_check(directory: Path) -> int:
    """Read stored state as serve does, without changing it."""
    if not (directory / "state.json").exists():
        print("state-check: no state.json")
        return 0
    try:
        _ = admission_state.read_state(directory)
    except ValueError as error:
        print(f"state-check: {error}", file=sys.stderr)
        return 2
    print("state-check: state.json reads")
    return 0


def _older_caller(pid: int, args: list[str], proc: Proc, scripts: dict[str, bytes],
                  versions: dict[str, str], current_version: str) -> bool:
    """Require matching entry content and a recorded version of the loaded admission code."""
    for argument in args:
        name = Path(argument).name
        if name not in scripts:
            continue
        candidate = Path(argument)
        if not candidate.is_absolute():
            candidate = proc.path / str(pid) / "cwd" / candidate
        try:
            if candidate.read_bytes() != scripts[name]:
                return True
        except OSError:
            return True
        identity = proc.owner_start(pid)
        if not isinstance(identity, LiveOwnerIdentity):
            return True
        version = versions.get(records.run_owner(pid, identity.start_time), "")
        if not version or not current_version or version != current_version:
            return True
    return False

def drain_check(directory: Path, *, service: bool, include_gate_callers: bool, proc: Proc) -> int:
    """Read admission owners and callers without changing admission state."""
    waiting: list[str] = []
    reserved: list[str] = []
    owners: list[wire.Owner] = []
    versions: dict[str, str] = {}
    if service:
        try:
            state = admission_state.read_state(directory)
        except FileNotFoundError:
            state = ServiceState({}, {}, {}, records.ReadyToStart())
        versions = state.caller_versions
        rows = [(record.reservation_id, reservation_row(record)) for record in state.reservations.values()]
        owners = [place.owner for place in state.places.values()
                  if place.episode not in state.reservations]
    else:
        rows = [(path.name, row) for path, row in gate.reservation_rows(directory)]
        owners = []
        for path in directory.glob("*.waiting"):
            row = gate.read_waiter(path)
            owners.append(wire.Owner(row["pid"], row["start_time"]))
    for owner in owners:
        if proc.owner_start(owner.pid) == LiveOwnerIdentity(owner.start_time):
            waiting.append(records.run_owner(owner.pid, owner.start_time))
    for name, row in rows:
        live = proc.owner_start(row["pid"]) == LiveOwnerIdentity(row["start_time"])
        if not isinstance(proc.lifetime(row, live), gate.EndedStep):
            reserved.append(name)
    clients: list[str] = []
    names: set[str] = set(ADMISSION_CALLERS) if not service or include_gate_callers else set()
    if service:
        names.update(("admission_client.py", "queue_place.py"))
    scripts: dict[str, bytes] = {}
    root = Path(__file__).resolve().parents[1]
    for name in names:
        try:
            scripts[name] = (root / ADMISSION_CALLERS[name]).read_bytes()
        except OSError:
            scripts[name] = b""
    current_version = admission_code.admission_code_version(root)
    for pid in proc.processes():
        if pid == os.getpid():
            continue
        try:
            args = read_proc_text(proc.path / str(pid) / "cmdline").split("\0")
        except OSError:
            continue
        if _older_caller(pid, args, proc, scripts, versions, current_version):
            clients.append(str(pid))
    if not any((waiting, reserved, clients)):
        print("drained")
        return 0
    for label, members in (("waiters", waiting), ("reservations", reserved), ("clients", clients)):
        print(f"{label}: {len(members)}" + (": " + ", ".join(members[:5]) if members else ""))
    return 1


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("command", choices=("serve", "drain-check", "state-check"))
    default_state_dir = store.root() / "admission"
    _ = parser.add_argument("--state-dir", type=Path, default=default_state_dir)
    _ = parser.add_argument("--service", action="store_true")
    class Arguments(argparse.Namespace):
        command: str = ""
        service: bool = False
        # argparse skips a default when the namespace already has the attribute.
        state_dir: Path = default_state_dir
    args = parser.parse_args(namespace=Arguments())
    try:
        if args.command == "drain-check":
            return drain_check(args.state_dir, service=args.service,
                               include_gate_callers=args.state_dir == default_state_dir, proc=SystemProc())
        if args.command == "state-check":
            return state_check(args.state_dir)
        from scripts.build_queue.scaler_reading import ScalerChild

        # The AWS reading runs in a child process, so its CPU time never delays an answer of the loop thread.
        server = AdmissionServer(args.state_dir, SystemClock(), SystemReadings(), SystemProc(),
                                 trace_policy=memory_trace.read_policy(), scaler_reader=ScalerChild(answer_limit=_aws_call_limit))
        try:
            server.serve_forever()
        finally:
            server.close()
        if server.replace_in_place:
            # The new code takes the same socket without the systemd restart delay; a failed start restarts as before.
            os.set_inheritable(LISTEN_FD, True)
            os.environ[ADMISSION_SOURCE_RELOAD] = "1"
            print(f"memory admission: reload {server.reload_cause}", file=sys.stderr, flush=True)
            os.execv(sys.executable, sys.orig_argv)
        return 0
    except override_guard.SharedStateWriteRefused as error:
        print(str(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
