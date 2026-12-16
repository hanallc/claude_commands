"""Stop a verified run and send its notice."""
from __future__ import annotations

from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
import fcntl
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from typing import Literal, NotRequired, TypedDict, cast

from scripts.agents import detached_runs, worker_lifecycle
from scripts.alerts import switch
from scripts.aws_target import gpu_trial_records
from scripts.build_queue import admission_client, admission_wire, execution_identity, placement
from scripts.lib import atomic_file, boot_identity, process_start, process_stop
from scripts.lib.user_zone import user_zone
from scripts.lint import memory_admit
from scripts.mac_test import claim_state
from scripts.message import send_budget, session_send
from scripts.build_queue import kill_action


RECOVERY_THREAD = "build kill recovery"


class StopState(StrEnum):
    STOPPING = "Stopping"
    STOPPED = "Stopped"
    UNCONFIRMED = "Stop unconfirmed"
    ALREADY_ENDED = "Run already ended"


class DeliveryState(StrEnum):
    PENDING = ""
    SENT = "Message sent"
    QUEUED = "Message queued"
    FAILED = "Message failed"
    # The Alerts page switched the Kill notice off.
    OFF = "Message switched off"


class KillOffer(TypedDict):
    handle: str
    kill_number: int
    pid: int
    started_by: str
    recipient_name: str
    step: str
    message: str


class KillResult(TypedDict):
    reference: str
    kill_number: NotRequired[int]
    step: str
    pid: int
    stop: Literal[StopState.STOPPING, StopState.STOPPED, StopState.UNCONFIRMED, StopState.ALREADY_ENDED]
    delivery: Literal[DeliveryState.PENDING, DeliveryState.SENT, DeliveryState.QUEUED, DeliveryState.FAILED, DeliveryState.OFF]
    time: str
    recipient_name: str
    recipient_role: str
    reason: NotRequired[str]


@dataclass(frozen=True)
class StopRequested:
    """The action records the request before it sends TERM."""


@dataclass(frozen=True)
class OutsidePausePending:
    """The action can have processes that need SIGCONT."""

    boot_id: str
    members: tuple[process_stop.ProcessLifetime, ...]


@dataclass(frozen=True)
class GateStopSent:
    """TERM went to the gate.py child. The stop ends when the copies.py run ends."""


@dataclass(frozen=True)
class AwaitingRemoteEnd:
    """The local run ended. Recovery checks the remote claims again."""

    outcome: Literal[StopState.STOPPED, StopState.ALREADY_ENDED]


@dataclass(frozen=True)
class SendingNotice:
    """The run ended after acceptance. The notice is pending."""


@dataclass(frozen=True)
class FinishedStop:
    """The action is complete."""

    finished_at: float = 0


@dataclass(frozen=True)
class SavedKillAction:
    id: str
    run: kill_action.KillCandidate | kill_action.VerifiedVerifyCall | kill_action.OutsideKillCandidate | kill_action.GateRunCandidate
    result: KillResult
    recipient: kill_action.NoticeRecipient
    message: str
    stage: StopRequested | OutsidePausePending | GateStopSent | AwaitingRemoteEnd | SendingNotice | FinishedStop
    route: kill_action.DetachedCommand | kill_action.OutsideCommandTree | kill_action.OutsideProcessTree | kill_action.GateChild
    remote_claims: tuple[placement.ProviderClaimReference, ...] = ()


def remote_claim_ended(claim: placement.ProviderClaimReference) -> bool:
    """Confirm that the exact GPU trial or Mac claim has ended."""
    try:
        if (claim.target, claim.provider) == ("hana-gpu", "ssh"):
            trial = execution_identity.assigned_claim_id(claim.episode, claim.attempt)
            if trial != claim.claim_id:
                return False
            if gpu_trial_records.assigned_gpu_cleanup_confirmed(trial, require_cleanup_record=True):
                return True
            status = admission_client.placement_status(claim.episode, claim.attempt).status
            return (isinstance(status, admission_wire.KnownPlacementStatus) and status.claim == claim
                    and placement.assigned_claim_reference(status.assignment) == claim
                    and isinstance(status.state, placement.ClosedAssignment)
                    and gpu_trial_records.settled_gpu_attempt_never_booked(trial))
        if (claim.target, claim.provider) == ("mac", "mac"):
            paths = claim_state.state_paths()
            identity = claim_state.ClaimIdentity(claim.claim_id, claim.episode, claim.attempt)
            # Read the claim and any fence under the same lock as release and retirement.
            with paths.lock.open("rb") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                claims = (*claim_state.read_claims(paths), *claim_state.read_lost_mac_fences(paths))
                return (not claim_state.pending_start_exists(paths, identity)
                        and all(claim_state.claim_identity(held.record) != identity for held in claims))
    except (OSError, ValueError, subprocess.SubprocessError, admission_wire.AdmissionUnavailable):
        return False
    return False


def notification(run: kill_action.KillCandidate | kill_action.VerifiedVerifyCall | kill_action.OutsideKillCandidate | kill_action.GateRunCandidate,
                 at: datetime) -> str:
    return f'{detached_runs.BUILDS_STOP_REASON_PREFIX}{run.step}" (pid {run.row_pid}) from the Builds page at {at:%H:%M %Z}.'


@dataclass(frozen=True)
class RunningDetachedRun:
    """The record still shows an active run."""

    stop_committed: bool
    prior_refusal: bool


@dataclass(frozen=True)
class EndedDetachedRun:
    """The record shows completion or was pruned."""

    stop_committed: bool


@dataclass(frozen=True)
class ChangedDetachedRun:
    """The record lacks the saved identity or the completion contract."""


@dataclass(frozen=True)
class RefusedDetachedRun:
    """The detached stop refused the slice before it could finish the stop."""


def detached_run_state(
    route: kill_action.DetachedCommand, recipient: kill_action.NoticeRecipient, *, notice_id: str = "",
) -> RunningDetachedRun | EndedDetachedRun | ChangedDetachedRun | RefusedDetachedRun:
    try:
        raw = cast(object, json.loads(route.record.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return EndedDetachedRun(stop_committed=False)
    if not isinstance(raw, dict):
        return ChangedDetachedRun()
    record = cast(dict[str, object], raw)
    run_slice = record.get("command_slice")
    if (record.get("completion_after_slice_cleanup") is not True
            or record.get("run_id") != route.record.stem or record.get("staff_id") != recipient
            or not process_stop.is_slice_identity(run_slice) or run_slice != route.run_slice):
        return ChangedDetachedRun()
    owns_stop = bool(notice_id) and record.get("stop_notice_id") == notice_id
    committed = owns_stop and record.get("stop_pass_requested") is True
    prior_refusal = record.get("scope_error") == detached_runs.BUILDS_SLICE_STOP_REFUSAL
    if owns_stop and (not committed or prior_refusal):
        return RefusedDetachedRun()
    if record.get("status") == "running":
        return RunningDetachedRun(stop_committed=committed, prior_refusal=prior_refusal)
    return EndedDetachedRun(stop_committed=committed)


def request_stop(action: SavedKillAction) -> bool:
    """Ask the detached run stop path to stop the saved command."""
    route, run = action.route, action.run
    if not isinstance(route, kill_action.DetachedCommand):
        return False

    def can_stop() -> bool:
        state = detached_run_state(route, action.recipient, notice_id=action.id)
        if not isinstance(state, RunningDetachedRun):
            return False
        if state.stop_committed:
            return True
        if isinstance(run, kill_action.GateRunCandidate):
            return False
        if isinstance(run, kill_action.OutsideKillCandidate):
            return kill_action.outside_stop_route(run, action.recipient) == route
        if isinstance(run, kill_action.VerifiedVerifyCall):
            return kill_action.verify_call_route(run, action.recipient, memory_admit.process_table(kill_action.PROC)) == route
        return kill_action.stop_route(run, action.recipient, memory_admit.process_table(kill_action.PROC)) == route

    return detached_runs.stop_command(route.record, action.message.partition("\n")[0], check=can_stop,
                                      stop_notice_id=action.id)


@dataclass(frozen=True)
class RetryNotice:
    """The sender did not give a final delivery result."""


# The Kill notice row on the Alerts page (scripts/alerts/registry.py).
KILL_NOTICE_ALERT = 64


def deliver(action: SavedKillAction) -> DeliveryState | RetryNotice:
    from scripts.review_links.change_page import review_send_options

    if not switch.allowed(KILL_NOTICE_ALERT):
        return DeliveryState.OFF
    options = review_send_options(f"builds-kill:{action.id}", f"staff:{action.recipient}")
    response = subprocess.run(session_send.send_argv("--to", f"staff:{action.recipient}", "--from", "nate",
                                                     *options, "--text", action.message, urgent=False),
                              capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL,
                              timeout=send_budget.seconds(), check=False)
    output = response.stdout
    if response.returncode == 0 and (output.startswith("SENT:") or
            output.startswith("SKIPPED:") and "postmaster confirmed delivery" in output):
        return DeliveryState.SENT
    if (response.returncode == 1 and output.startswith("QUEUED:")
            or response.returncode == 0 and output.startswith(("KEPT:", "SKIPPED:"))):
        return DeliveryState.QUEUED
    if response.returncode and any(line.startswith(("REFUSED:", "FAILED:", "HELD:"))
                                   for line in (output, response.stderr)):
        return DeliveryState.FAILED
    if response.returncode == 2 and response.stderr.startswith("send.py: "):
        return DeliveryState.FAILED
    return RetryNotice()


@dataclass(frozen=True)
class CachedKillOffer:
    target: kill_action.AnyKillTarget
    expires_at: float


class KillActions:
    """Persist each stop, recover its notice, and publish recent results."""

    def __init__(self, root: Path,
                 outside_targets: Callable[[], dict[str, kill_action.OutsideKillTarget]] | None = None) -> None:
        self._outside_targets: Callable[[], dict[str, kill_action.OutsideKillTarget]] | None = outside_targets
        self._folder: Path = root / ".review-link-build-kill"
        self._key: bytes = secrets.token_bytes(32)
        self._lock: threading.Lock = threading.Lock()
        self._actions: dict[str, SavedKillAction] = {}
        self._offers: dict[str, CachedKillOffer] = {}
        self._retry: set[str] = set()
        self._worker: threading.Thread | None = None

    def handle(self, target: kill_action.AnyKillTarget, kill_number: int = 0) -> str:
        data = repr((target.candidate.reference, target.route, target.recipient, kill_number,
                     kill_action.remote_claims_for(target))).encode()
        return hmac.new(self._key, data, sha256).hexdigest()

    def _cache(self, action: SavedKillAction) -> None:
        with self._lock:
            self._actions[action.run.reference] = action

    def _read(self, reference: str) -> SavedKillAction:
        text = (self._folder / f"{reference}.json").read_text()
        action = admission_wire.parse_record(text, SavedKillAction)
        if action.result["reference"] != reference or action.run.reference != reference:
            raise ValueError("the Builds stop record has a different run")
        if re.fullmatch(r"[0-9a-f]{32}", action.id) is None:
            raise ValueError("the Builds stop record has an invalid notice ID")
        _ = action.result.setdefault("kill_number", 0)
        return action

    def _save(self, action: SavedKillAction) -> None:
        reference = action.result["reference"]
        atomic_file.write_text_atomic(self._folder / f"{reference}.json", admission_wire.encode_record(action),
                                      new_file_mode=0o600)
        self._cache(action)

    def _notice_path(self, reference: str, notice_id: str) -> Path:
        return self._folder / f"{reference}.{notice_id}.notice"

    def _track_notice(self, action: SavedKillAction) -> None:
        assert isinstance(action.route, kill_action.DetachedCommand)
        # Save the run path before the stop commit. The action file can disappear later.
        path = self._notice_path(action.run.reference, action.id)
        if not path.exists():
            atomic_file.write_text_atomic(path, str(action.route.record), new_file_mode=0o600)

    def _acknowledge_notice(self, record: Path, reference: str, notice_id: str) -> None:
        path = self._notice_path(reference, notice_id)
        if not path.exists():
            return
        try:
            # The atomic write syncs the file before replacement. Confirm the directory sync.
            atomic_file.sync_folder(self._folder)
            detached_runs.acknowledge_stop_notice(record, notice_id)
            path.unlink(missing_ok=True)
        except (OSError, ValueError, SystemExit) as error:
            print(f"review-links build kill {notice_id}: cannot acknowledge the stop notice: {error}", file=sys.stderr)

    def _release_notices(self, reference: str, active_id: str = "") -> None:
        for path in self._notice_files(reference):
            notice_id = path.stem.partition(".")[2]
            if notice_id != active_id:
                try:
                    record = Path(path.read_text())
                    if not record.is_absolute() or record.parent.name != worker_lifecycle.DETACHED_RUNS_DIR:
                        raise ValueError("the Builds notice has an invalid run path")
                    self._acknowledge_notice(record, reference, notice_id)
                except (OSError, ValueError) as error:
                    print(f"review-links build kill {path}: {error}", file=sys.stderr)

    def _notice_files(self, reference: str) -> Iterator[Path]:
        return (path for path in self._folder.glob(f"{reference}.*.notice")
                if re.fullmatch(r"[0-9a-f]{32}", path.stem.partition(".")[2]) is not None)

    @contextmanager
    def _record_lock(self, reference: str) -> Generator[None]:
        self._folder.mkdir(exist_ok=True, mode=0o700)
        descriptor = os.open(self._folder / f"{reference}.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    def _can_offer_retry(self, action: SavedKillAction,
                         target: kill_action.AnyKillTarget) -> bool:
        if not isinstance(action.stage, FinishedStop) or action.result["stop"] != StopState.UNCONFIRMED:
            return False
        if isinstance(action.route, kill_action.DetachedCommand) and self._notice_path(action.run.reference, action.id).exists():
            return False
        return (isinstance(target, (kill_action.OutsideKillTarget, kill_action.GateKillTarget, kill_action.TreeKillTarget))
                or action.result.get("reason") == detached_runs.BUILDS_SLICE_STOP_REFUSAL)

    def options(self, refresh_seconds: float,
                listed: frozenset[str] | None = None) -> tuple[dict[str, KillOffer], list[KillResult]]:
        now = time.time()
        cutoff = now - 2 * refresh_seconds
        with self._lock:
            for reference, action in tuple(self._actions.items()):
                if isinstance(action.stage, FinishedStop) and action.stage.finished_at <= cutoff:
                    del self._actions[reference]
            actions = dict(self._actions)
            self._offers = {reference: offer for reference, offer in self._offers.items() if offer.expires_at > now}
        for reference in listed or ():
            try:
                actions[reference] = self._read(reference)
            except FileNotFoundError:
                _ = actions.pop(reference, None)
        targets: dict[str, kill_action.AnyKillTarget] = {}
        # Each source reads on its own, so one failed read leaves the other rows their Kill.
        sources: tuple[Callable[[], Mapping[str, kill_action.AnyKillTarget]], ...] = (
            kill_action.live_targets, kill_action.live_gate_targets, *(() if self._outside_targets is None else (self._outside_targets,)))
        for source in sources:
            try:
                targets.update(source())
            except (OSError, ValueError, admission_wire.AdmissionUnavailable):
                continue
        now_in_zone = datetime.now(user_zone())
        offers: dict[str, KillOffer] = {}
        for reference, target in targets.items():
            if listed is not None and reference not in listed:
                continue
            action = actions.get(reference)
            if action is not None and not self._can_offer_retry(action, target):
                continue
            number = action.result.get("kill_number", 0) if action is not None else 0
            offers[reference] = {"handle": self.handle(target, number), "kill_number": number,
                                 "pid": target.candidate.row_pid, "started_by": target.starter,
                                 "recipient_name": target.recipient_name, "step": target.candidate.step,
                                 "message": notification(target.candidate, now_in_zone)}
        if offers:
            deadline = now + 2 * refresh_seconds
            with self._lock:
                self._offers.update({reference: CachedKillOffer(targets[reference], deadline) for reference in offers})
        return offers, [action.result for action in actions.values()]

    def _finish(self, action: SavedKillAction, result: KillResult) -> SavedKillAction:
        finished = replace(action, result=result, stage=FinishedStop(time.time()))
        self._save(finished)
        if isinstance(action.stage, (StopRequested, AwaitingRemoteEnd)) and isinstance(action.route, kill_action.DetachedCommand):
            self._acknowledge_notice(action.route.record, action.run.reference, action.id)
        return finished

    def _advance(self, action: SavedKillAction, *, recover_orphan: bool = False) -> SavedKillAction:
        if isinstance(action.stage, OutsidePausePending):
            return self._recover_outside_pause(action, action.stage)
        if isinstance(action.stage, AwaitingRemoteEnd):
            action = self._local_ended(action, action.stage.outcome)
        elif isinstance(action.stage, (StopRequested, GateStopSent)) and isinstance(action.route, kill_action.GateChild):
            action = self._advance_gate_run(action, action.route)
        elif isinstance(action.stage, StopRequested):
            route = action.route
            if isinstance(route, kill_action.OutsideProcessTree):
                return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED,
                                             "reason": "The saved stop uses an older process list."})
            elif isinstance(route, kill_action.OutsideCommandTree):
                action = self._advance_outside_tree(action, recover_orphan=recover_orphan)
            elif isinstance(route, kill_action.DetachedCommand):
                action = self._advance_detached(action, route, recover_orphan=recover_orphan)
        if isinstance(action.stage, SendingNotice):
            if isinstance(action.route, kill_action.DetachedCommand):
                self._acknowledge_notice(action.route.record, action.run.reference, action.id)
            try:
                delivery = deliver(action)
            except (OSError, ValueError, subprocess.SubprocessError):
                return action
            if isinstance(delivery, RetryNotice):
                return action
            return self._finish(action, {**action.result, "delivery": delivery})
        return action

    def _local_ended(self, action: SavedKillAction,
                     outcome: Literal[StopState.STOPPED, StopState.ALREADY_ENDED] = StopState.STOPPED
                     ) -> SavedKillAction:
        if not all(remote_claim_ended(claim) for claim in action.remote_claims):
            if not isinstance(action.stage, AwaitingRemoteEnd):
                action = replace(action, stage=AwaitingRemoteEnd(outcome),
                                 result={**action.result, "stop": StopState.UNCONFIRMED})
                self._save(action)
            return action
        if outcome == StopState.ALREADY_ENDED:
            return self._finish(action, {**action.result, "stop": outcome})
        action = replace(action, stage=SendingNotice(), result={**action.result, "stop": StopState.STOPPED})
        self._save(action)
        return action

    def _advance_gate_run(self, action: SavedKillAction, route: kill_action.GateChild) -> SavedKillAction:
        """Send TERM once to the checked process; the stop is done only when the run (copies.py or verify.sh) ends."""
        run = action.run
        if not isinstance(run, kill_action.GateRunCandidate):
            return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED,
                                         "reason": "The saved stop names a different run."})
        if not kill_action.live(run.row_pid, run.row_start):
            outcome = StopState.STOPPED if isinstance(action.stage, GateStopSent) else StopState.ALREADY_ENDED
            return self._local_ended(action, outcome)
        if isinstance(action.stage, StopRequested):
            try:
                with process_stop.pin_process(process_stop.ProcessLifetime(route.pid, route.start)) as descriptor:
                    signal.pidfd_send_signal(descriptor, signal.SIGTERM)
            except ProcessLookupError:
                # The child already ended. copies.py removes its copy and ends after it.
                pass
            except OSError as error:
                print(f"review-links build kill {run.reference}: {error}", file=sys.stderr)
                return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED,
                                             "reason": "The server could not signal the run."})
            action = replace(action, stage=GateStopSent())
            self._save(action)
        return action

    def _advance_outside_tree(self, action: SavedKillAction, *, recover_orphan: bool) -> SavedKillAction:
        run = action.run
        if isinstance(run, kill_action.KillCandidate):
            # A session Cargo step stops from its queue place process (List 1010 row e).
            run = kill_action.OutsideKillCandidate(run.holder_pid, run.holder_start, run.step)
        if recover_orphan or not isinstance(run, kill_action.OutsideKillCandidate):
            return self._finish_interrupted_outside_stop(action)
        try:
            outcome = kill_action.stop_outside_tree(run, save_pause=lambda members: self._save_outside_pause(action, members))
        except kill_action.OutsidePauseRecoveryNeeded:
            raise
        except (OSError, ValueError) as error:
            print(f"review-links build kill {action.run.reference}: {error}", file=sys.stderr)
            reason = "The server could not check or signal the process tree."
        else:
            if isinstance(outcome, kill_action.OutsideTreeEmpty):
                return self._local_ended(action)
            reason = (outcome.reason if isinstance(outcome, kill_action.OutsideIdentityUnconfirmed)
                      else f"Still running after Kill: pid {outcome.pid}")
        return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED, "reason": reason})

    def _save_outside_pause(self, action: SavedKillAction, members: tuple[process_stop.ProcessLifetime, ...]) -> None:
        stage = OutsidePausePending(boot_identity.boot_identity(), members) if members else StopRequested()
        try:
            self._save(replace(action, stage=stage))
        except OSError as error:
            raise kill_action.OutsidePauseRecoveryNeeded(str(error)) from error

    def _finish_interrupted_outside_stop(self, action: SavedKillAction) -> SavedKillAction:
        return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED,
                                     "reason": "The stop was interrupted before the tree could be confirmed empty."})

    def _recover_outside_pause(self, action: SavedKillAction, pause: OutsidePausePending) -> SavedKillAction:
        if pause.boot_id != boot_identity.boot_identity():
            return self._finish_interrupted_outside_stop(action)
        pending: list[process_stop.ProcessLifetime] = []
        failure = None
        for process in pause.members:
            try:
                observed = process_start.proc_table_start(process.pid, kill_action.PROC)
                if isinstance(observed, process_start.Unreadable):
                    raise OSError(f"Cannot read PID {process.pid}: {observed.reason}")
                if observed == process_start.Started(process.start):
                    with process_stop.pin_process(process) as descriptor:
                        kill_action.resume_outside_process(descriptor)
            except ProcessLookupError:
                continue
            except OSError as error:
                pending.append(process)
                failure = error
        if failure is not None:
            if len(pending) < len(pause.members):
                self._save(replace(action, stage=replace(pause, members=tuple(pending))))
            raise failure
        return self._finish_interrupted_outside_stop(action)

    def _advance_detached(self, action: SavedKillAction, route: kill_action.DetachedCommand, *,
                          recover_orphan: bool) -> SavedKillAction:
        if action.result["stop"] != StopState.STOPPING:
            action = replace(action, result={**action.result, "stop": StopState.STOPPING})
            self._save(action)
        self._track_notice(action)
        state = detached_run_state(route, action.recipient, notice_id=action.id)
        if isinstance(state, RunningDetachedRun):
            retry = False
            try:
                _ = request_stop(action)
            except detached_runs.BuildsSliceStopRefused:
                return self._refuse_detached(action)
            except detached_runs.BuildsSliceProcessSurvived as error:
                return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED, "reason": str(error)})
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"review-links build kill {action.run.reference}: {error}", file=sys.stderr)
                retry = True
            state = detached_run_state(route, action.recipient, notice_id=action.id)
            if recover_orphan and isinstance(state, RunningDetachedRun) and state.stop_committed:
                detached_runs.reap_orphan(route.record)
                state = detached_run_state(route, action.recipient, notice_id=action.id)
            if isinstance(state, RunningDetachedRun):
                if not state.stop_committed and not retry:
                    if state.prior_refusal:
                        return self._refuse_detached(action)
                    return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED})
                return action
        if isinstance(state, ChangedDetachedRun):
            return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED})
        if isinstance(state, RefusedDetachedRun):
            return self._refuse_detached(action)
        if not state.stop_committed:
            return self._local_ended(action, StopState.ALREADY_ENDED)
        if not process_stop.slice_has_ended(route.run_slice):
            return action
        cleanup = process_stop.unconfirmed_gate_controllers(route.run_slice)
        details = (*cleanup.units, *(f"unreadable controller record {record.path.name}: {record.reason}"
                                     for record in cleanup.unreadable_records))
        if details:
            print(f"review-links build kill {action.run.reference}: cleanup unconfirmed for {', '.join(details)}",
                  file=sys.stderr)
            return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED})
        return self._local_ended(action)

    def _refuse_detached(self, action: SavedKillAction) -> SavedKillAction:
        return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED,
                                     "reason": detached_runs.BUILDS_SLICE_STOP_REFUSAL})

    def _recover(self, references: tuple[str, ...]) -> None:
        for reference in references:
            try:
                with self._record_lock(reference):
                    try:
                        action = self._read(reference)
                    except FileNotFoundError:
                        self._release_notices(reference)
                    else:
                        if isinstance(action.stage, FinishedStop):
                            self._release_notices(reference)
                        else:
                            self._release_notices(reference, action.id)
                            action = self._advance(action, recover_orphan=True)
                            if not isinstance(action.stage, FinishedStop):
                                continue
                    if not any(self._notice_files(reference)):
                        with self._lock:
                            self._retry.discard(reference)
            except (OSError, ValueError) as error:
                print(f"review-links build kill {reference}: {error}", file=sys.stderr)

    def retry_pending(self) -> None:
        """Start one recovery pass from the server maintenance cycle."""
        with self._lock:
            if self._retry and (self._worker is None or not self._worker.is_alive()):
                self._worker = threading.Thread(target=self._recover, args=(tuple(self._retry),),
                                                name=RECOVERY_THREAD, daemon=True)
                self._worker.start()

    def resume(self) -> None:
        references = {path.stem for path in self._folder.glob("*.json")}
        references.update(path.name.partition(".")[0] for path in self._folder.glob("*.notice"))
        for reference in sorted(references):
            if re.fullmatch(r"[0-9a-f]{64}", reference) is None:
                continue
            try:
                with self._record_lock(reference):
                    active_id = ""
                    try:
                        action = self._read(reference)
                    except FileNotFoundError:
                        pass
                    else:
                        self._cache(action)
                        if not isinstance(action.stage, FinishedStop):
                            active_id = action.id
                    self._release_notices(reference, active_id)
                    if active_id or any(self._notice_files(reference)):
                        with self._lock:
                            self._retry.add(reference)
            except (OSError, ValueError) as error:
                print(f"review-links build kill {reference}: {error}", file=sys.stderr)
                continue
        self.retry_pending()

    def stop(self, reference: str, handle: str, words: str, kill_number: int = 0) -> KillResult | kill_action.NoStopRoute:
        if re.fullmatch(r"[0-9a-f]{64}", reference) is None:
            return kill_action.NoStopRoute()
        with self._lock:
            offered = self._offers.get(reference)
        if offered is None or offered.expires_at <= time.time():
            return kill_action.NoStopRoute()
        target = offered.target
        if not hmac.compare_digest(self.handle(target, kill_number), handle):
            return kill_action.NoStopRoute()
        run = target.candidate
        with self._record_lock(reference):
            try:
                previous = self._read(reference)
            except FileNotFoundError:
                current_number = 0
            else:
                if not self._can_offer_retry(previous, target):
                    return kill_action.NoStopRoute()
                current_number = previous.result.get("kill_number", 0)
            if current_number != kill_number:
                return kill_action.NoStopRoute()
            if isinstance(target, kill_action.OutsideKillTarget):
                current = self._outside_targets().get(reference) if self._outside_targets is not None else None
                if current is None or self.handle(current, kill_number) != handle:
                    return kill_action.NoStopRoute()
            if isinstance(target, kill_action.TreeKillTarget):
                current_tree = kill_action.live_targets().get(reference)
                if current_tree is None or self.handle(current_tree, kill_number) != handle:
                    return kill_action.NoStopRoute()
            if isinstance(target, kill_action.GateKillTarget):
                # Use the same source that offered the route.
                current_gate = (kill_action.live_gate_targets() if target.route.program == "gate.py" else kill_action.live_targets()).get(reference)
                if current_gate is None or self.handle(current_gate, kill_number) != handle:
                    return kill_action.NoStopRoute()
            route = target.route
            state = detached_run_state(route, target.recipient) if isinstance(route, kill_action.DetachedCommand) else None
            if isinstance(state, (ChangedDetachedRun, RefusedDetachedRun)):
                return kill_action.NoStopRoute()
            if isinstance(target, kill_action.KillTarget) and isinstance(route, kill_action.DetachedCommand) and isinstance(state, RunningDetachedRun):
                queued = (kill_action.current_verify_target(run)
                          if isinstance(run, kill_action.VerifiedVerifyCall) and not target.remote_claims
                          else kill_action.live_targets().get(reference))
                if not isinstance(queued, kill_action.KillTarget) or self.handle(queued, kill_number) != handle:
                    state = detached_run_state(route, target.recipient)
                    if not isinstance(state, EndedDetachedRun):
                        return kill_action.NoStopRoute()
            at = datetime.now(user_zone())
            message = notification(run, at)
            result: KillResult = {"reference": reference, "kill_number": current_number + 1, "step": run.step,
                                  "pid": run.row_pid,
                                  "stop": StopState.STOPPING, "delivery": DeliveryState.PENDING,
                                  "time": at.strftime("%H:%M %Z"), "recipient_name": target.recipient_name,
                                  "recipient_role": target.recipient_role}
            body = f"{message}\n{words}" if words else message
            action = SavedKillAction(secrets.token_hex(16), run, result, target.recipient, body, StopRequested(),
                                     route, kill_action.remote_claims_for(target))
            self._save(action)
            try:
                action = (self._local_ended(action, StopState.ALREADY_ENDED) if isinstance(state, EndedDetachedRun)
                          else self._advance(action))
            except (OSError, ValueError) as error:
                print(f"review-links build kill {reference}: {error}", file=sys.stderr)
                action = self._read(reference)
            if not isinstance(action.stage, FinishedStop) or any(self._notice_files(reference)):
                with self._lock:
                    self._retry.add(reference)
            return action.result
