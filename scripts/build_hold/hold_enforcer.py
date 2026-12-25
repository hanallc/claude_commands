#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Stop tests and builds outside a natedev hold, independent of their launch path."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, cast

from scripts.build_queue import admission_state as saved_admission
from scripts.agents import detached_run_process
from scripts.build_hold.owning_session import NoOwningSession, OwningSession
from scripts.build_hold import build_hold
from scripts.build_queue import admission_protocol, admission_records, admission_service, placement
from scripts.build_targets import target_config
from scripts.mac_test import claim_state
from scripts.build_hold import override_guard
from scripts.build_hold.shared_state_defaults import DEFAULT_ENFORCER_DIRECTORY as DEFAULT_STATE_DIRECTORY
from scripts.build_hold.shared_state_defaults import hold_target, ssh_hold_target, target_directory
from scripts.buildlog.parse import CARGO_BUILD_VERBS, cargo_subcommand
from scripts.lib.suite_runners import SUITE_RUNNERS, starts_suite_runner

from scripts.direct import step_record
from scripts.buildlog import store
from scripts.lib.boot_identity import boot_identity
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.user_zone import user_zone
from scripts.production.hold_words import WordsNotRecorded


def ci_placement_lines(proc_root: Path) -> list[str]:
    """Name live local CI placements from the existing admission records."""
    from scripts.build_queue import admission_protocol as wire, placement
    from scripts.buildlog import store

    try:
        state = saved_admission.read_state(store.root() / "admission")
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as error:
        return [f"CI placements unreadable: {error}"]
    rows: dict[str, tuple[str, str, datetime, int]] = {}
    for episode, record in state.reservations.items():
        if not isinstance(record.place, wire.LocalPlace):
            continue
        if (build_hold.process_start_time(record.owner.pid, proc_root) == record.owner.start_time
                and build_hold.ci_process(record.owner.pid, record.owner.start_time, proc_root)):
            rows[episode] = ("running", record.queue_waiter.get("session_name") or record.step,
                             build_hold.aware_instant(record.admitted_at), record.owner.pid)
    for episode, request in state.placement_requests.items():
        if episode in rows or not build_hold.ci_process(request.owner.pid, request.owner.start_time, proc_root):
            continue
        saved = state.assignments.get(state.current_assignments.get(episode, ""))
        if saved is not None:
            if not isinstance(saved.state, placement.CurrentAssignment) or saved.assignment.destination.provider != "local":
                continue
            status, since = "running", saved.assignment.since
        else:
            if (not any(candidate.destination.provider == "local" for candidate in request.constraints.candidates)
                    or any(item.assignment.episode == episode and isinstance(item.state, placement.ClosedAssignment)
                           and item.state.reason in {"completed", "cancelled"} for item in state.assignments.values())):
                continue
            status, since = "queued", request.since
        rows[episode] = (status, request.identity.name or request.identity.step or request.profile.step,
                         datetime.fromtimestamp(since, timezone.utc), request.owner.pid)
    for place in state.places.values():
        if place.episode in rows or place.episode in state.placement_requests:
            continue
        if build_hold.ci_process(place.owner.pid, place.owner.start_time, proc_root):
            rows[place.episode] = ("queued", place.queue_identity["session_name"] or place.queue_identity["step"],
                datetime.fromtimestamp(place.since, timezone.utc), place.owner.pid)
    return [f"  CI {status}: {name} since {since.astimezone(user_zone()):%Y-%m-%d %H:%M:%S %Z} (pid {pid})"
            for status, name, since, pid in sorted(rows.values(), key=lambda row: (row[2], row[3]))]


def admission_state() -> saved_admission.ServiceState:
    """Read the durable admission state, or raise OSError when it is unavailable."""
    try:
        return saved_admission.read_state(store.root() / "admission")
    except (OSError, ValueError) as error:
        raise OSError(f"admission state unavailable: {error}") from error


def reservation_owners(state: saved_admission.ServiceState) -> frozenset[build_hold.ProcessIdentity]:
    """Name the owner of each durable grant."""
    return frozenset(build_hold.ProcessIdentity(record.owner.pid, record.owner.start_time)
                     for record in state.reservations.values())


def admitted_processes() -> frozenset[build_hold.ProcessIdentity]:
    """Read durable grants, which precede replies and the next decision pass."""
    return reservation_owners(admission_state())


# Seconds between TERM and KILL for a stopped build, and the base wait to confirm a stopped step runner.
TERM_GRACE_SECONDS = 2


def remote_runners(target: str) -> frozenset[build_hold.ProcessIdentity]:
    """Read the local runner of each started step on the target.

    A queued step needs no stop: the queue gives it no launch permission while the target is held.
    """
    try:
        state = saved_admission.read_state(store.root() / "admission")
    except FileNotFoundError:
        return frozenset()
    host = store.host_name()
    runners: set[build_hold.ProcessIdentity] = set()
    for key in state.current_assignments.values():
        saved = state.assignments.get(key)
        if saved is None:
            continue
        assignment = saved.assignment
        runner = saved.holder
        if (assignment.destination.target != target or assignment.owner.host != host
                or not isinstance(saved.state, placement.CurrentAssignment)
                or not isinstance(saved.terminal_report, placement.NoTerminalReport)
                or not isinstance(saved.permission, placement.PermissionConsumed)
                or not isinstance(runner, placement.ClaimHolderIdentity) or runner.host != host):
            continue
        runners.add(build_hold.ProcessIdentity(runner.pid, runner.start_time))
    return frozenset(runners)


def step_runs_again(process: build_hold.AuditProcess, processes: Mapping[int, build_hold.AuditProcess]) -> bool:
    """Tell if the stopped runner is an offload.py step under a verify.sh call that asks for the step again.

    The Mac Linux holder is the gate process itself, and a direct offload.py call has no verify.sh call above it:
    a stop ends the whole run.
    """
    target = python_target(process.argv[1:]) if process.argv and Path(process.argv[0]).name.startswith("python") else ()
    return (bool(target) and Path(target[0]).name == "offload.py"
            and any(verify_arguments(parent.argv) for parent in build_hold.audit_ancestors(process, processes)))


def kept_remote_runs(
    target: str, processes: Mapping[int, build_hold.AuditProcess], *,
    claims: Sequence[claim_state.HeldClaim] = (), include_guest: bool = False,
    exempt_session: str = "", before: float = math.inf,
) -> tuple[build_hold.ProcessIdentity, ...]:
    """Keep live runs with launch permission, including retained steps that ended."""
    kept: set[build_hold.ProcessIdentity] = set()

    def live(identity: build_hold.ProcessIdentity) -> bool:
        process = processes.get(identity.pid)
        return process is not None and process.identity == identity

    def keep_owner(owner: build_hold.ProcessIdentity, *, fallback: tuple[build_hold.ProcessIdentity, ...] = ()) -> None:
        if not live(owner):
            return
        process = processes[owner.pid]
        lineage = (process, *build_hold.audit_ancestors(process, processes))
        gates = [item.identity for item in lineage if is_outermost_gate(item, build_hold.audit_ancestors(item, processes))]
        kept.update(recorded_runs({owner}, processes) or gates or fallback or (owner,))

    if target not in ("mac", "mac-linux"):
        for runner in remote_runners(target):
            keep_owner(runner)
        return tuple(sorted(kept, key=lambda run: run.pid))

    try:
        state = saved_admission.read_state(store.root() / "admission")
    except FileNotFoundError:
        state = saved_admission.ServiceState({}, {}, {}, admission_records.ReadyToStart())
    except (OSError, ValueError, AttributeError, TypeError, KeyError, OverflowError) as error:
        raise claim_state.StateReadError(f"cannot read the queue state at {store.root() / 'admission/state.json'}") from error
    host = store.host_name()
    guest_owners: set[build_hold.ProcessIdentity] = set()
    attempts: set[tuple[str, str]] = set()
    for saved in state.assignments.values():
        step = saved.assignment
        if step.destination.target != target and not (include_guest and saved_admission.is_mac_linux_guest(step.destination)):
            continue
        attempts.add((step.episode, step.attempt))
        if (step.owner.host == host and isinstance(saved.state, placement.CurrentAssignment)
                and saved_admission.is_mac_linux_guest(step.destination)):
            guest_owners.add(build_hold.ProcessIdentity(step.owner.pid, step.owner.start_time))
        if (step.owner.host != host or not isinstance(saved.permission, placement.PermissionConsumed)
                or saved.permission.consumed_at >= before
                or (exempt_session and isinstance(step.session, OwningSession) and step.session.session_id == exempt_session)):
            continue
        request = state.placement_requests.get(step.episode)
        if request is not None and request.owner == step.owner and isinstance(request.run, admission_protocol.RunIdentity):
            run = build_hold.ProcessIdentity(request.run.pid, request.run.start_time)
            if live(run):
                kept.add(run)
                continue
        owner = build_hold.ProcessIdentity(step.owner.pid, step.owner.start_time)
        runner = saved.holder
        if (isinstance(saved.state, placement.CurrentAssignment)
                and isinstance(saved.terminal_report, placement.NoTerminalReport)
                and isinstance(runner, placement.ClaimHolderIdentity) and runner.host == host):
            identity = build_hold.ProcessIdentity(runner.pid, runner.start_time)
            if live(identity):
                keep_owner(identity, fallback=(owner,) if live(owner) else ())
                continue
        keep_owner(owner)

    for claim in claims:
        record = claim.record
        if ((record["episode"], record["attempt"]) in attempts or "wait_released" in record
                or "replaced_reservation" in record
                or (exempt_session and record.get("holder_session") == exempt_session)):
            continue
        identity = build_hold.ProcessIdentity(record["pid"], record["proc_start"])
        # A guest gate takes its claim, with its own ids, before its launch permission.
        # The assignment of its owner tells if it started.
        if record["claim_id"].startswith(claim_state.MAC_LINUX_CLAIM_ID_PREFIX) and live(identity):
            process = processes[identity.pid]
            if any(item.identity in guest_owners for item in (process, *build_hold.audit_ancestors(process, processes))):
                continue
        keep_owner(identity)
    return tuple(sorted(kept, key=lambda run: run.pid))


def stop_step_runner(identity: build_hold.ProcessIdentity, proc_root: Path, *,
                     signal_process: Callable[[int, int], None] = os.kill,
                     clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> None:
    """Send TERM to a step runner and confirm its exit; a runner that ignores TERM gets one KILL.

    The KILL ends the stop, so the enforcer does not send TERM again on its next pass.
    """
    signal_process(identity.pid, signal.SIGTERM)
    if runner_ended(identity, proc_root, clock=clock, sleep=sleep):
        return
    if build_hold.process_start_time(identity.pid, proc_root) == identity.start_time:
        with suppress(ProcessLookupError):
            signal_process(identity.pid, signal.SIGKILL)


def runner_ended(identity: build_hold.ProcessIdentity, proc_root: Path, *,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> bool:
    """Confirm that a stopped step runner exited. It stops its remote command and gives its claim back first."""
    from scripts.lib import conf

    try:
        with conf.diagnostics(report=False):
            cleanup = conf.read("mac_test").number("leftover_timeout_s")
    except conf.Unusable:
        cleanup = 0
    deadline = clock() + TERM_GRACE_SECONDS + cleanup
    while build_hold.process_start_time(identity.pid, proc_root) == identity.start_time:
        if clock() >= deadline:
            return False
        sleep(0.2)
    return True


@dataclass(frozen=True)
class AdmissionUnreadable:
    """The drain cannot read the admission state."""
    reason: str


def taken_runs(state: saved_admission.ServiceState, proc_root: Path) -> frozenset[build_hold.ProcessIdentity]:
    """Name each live run that natedev took, by its run controller process.

    A verify run slot holds natedev from the first local grant to the end of the outer verify call.
    A local reservation holds its run, or its owner when it has no run.
    """
    runs = {build_hold.ProcessIdentity(slot.owner.pid, slot.owner.start_time)
            for slot in admission_service.saved_verify_run_slots(state).values()}
    for record in state.reservations.values():
        # A grant returned before launch did not use natedev.
        if (isinstance(record.place, admission_protocol.LocalPlace)
                and not isinstance(record.ending, saved_admission.LocalGrantReturned)):
            run = record.owner if isinstance(record.run, admission_protocol.NoRun) else record.run
            runs.add(build_hold.ProcessIdentity(run.pid, run.start_time))
    return frozenset(run for run in runs if build_hold.process_start_time(run.pid, proc_root) == run.start_time)


def recorded_runs(
    candidates: set[build_hold.ProcessIdentity], processes: Mapping[int, build_hold.AuditProcess],
) -> frozenset[build_hold.ProcessIdentity]:
    """Name the run that BUILDLOG_RUN records for each candidate, when that run is a live ancestor."""
    runs: set[build_hold.ProcessIdentity] = set()
    for candidate in candidates:
        process = processes[candidate.pid]
        lineage = (process, *build_hold.audit_ancestors(process, processes))
        recorded = next((value for item in lineage if (value := item.environment.get("BUILDLOG_RUN"))), "")
        runs.update(item.identity for item in lineage
                    if f"{item.identity.pid}:{item.identity.start_time}" == recorded)
    return frozenset(runs)


@dataclass(frozen=True)
class WaitingRun:
    process: build_hold.AuditProcess
    owner: OwningSession | NoOwningSession


@dataclass(frozen=True)
class WorkingRun:
    process: build_hold.AuditProcess
    owner: OwningSession | NoOwningSession
    reason: str


@dataclass(frozen=True)
class StoppedRun:
    run: WaitingRun


@dataclass(frozen=True)
class RunIdentityChanged:
    run: WaitingRun


@dataclass(frozen=True)
class DetachedRun:
    supervisor: build_hold.AuditProcess
    path: Path


@dataclass(frozen=True)
class NoDetachedRun:
    pass



@dataclass(frozen=True)
class DetachedRunChanged:
    pass


@dataclass(frozen=True)
class NoStoppedRun:
    pass


NO_STOPPED_RUN = NoStoppedRun()


@dataclass(frozen=True)
class NoRunNotice:
    """No run owner can receive a named notice."""


NO_RUN_NOTICE = NoRunNotice()


REMOTE_STEP_STATES = frozenset({step_record.StepState.WAITING_MAC, step_record.StepState.ON_MAC,
                                step_record.StepState.WAITING_SSH, step_record.StepState.ON_SSH})


def remote_step_callers() -> frozenset[build_hold.ProcessIdentity] | build_hold.ClaimsUnreadable:
    """Name each verify call whose build waits for or runs on the Mac or AWS.

    A step that cannot run on natedev, or that waits for or runs on another target, puts no build on natedev.
    An unreadable record can name such a call, so it makes every claim unreadable.
    """
    callers: set[build_hold.ProcessIdentity] = set()
    try:
        paths = sorted(step_record.record_directory().glob("*.json"))
    except OSError as error:
        return build_hold.ClaimsUnreadable(f"step records: {error}")
    for path in paths:
        match step_record.read(path.stem):
            case step_record.UnreadableRecord(reason=reason):
                return build_hold.ClaimsUnreadable(f"{path}: {reason}")
            case step_record.StepRecord() as record if (
                    "natedev" not in record.eligible_targets or record.state in REMOTE_STEP_STATES):
                callers.add(build_hold.ProcessIdentity(record.pid, record.proc_start))
            case _:
                pass
    return frozenset(callers)


def claimed_processes(proc_root: Path = build_hold.PROC_ROOT) -> build_hold.LiveClaims | build_hold.ClaimsUnreadable:
    """Read local claim and step records without contacting the Mac or AWS.

    A verify call routed to the Mac or AWS counts as claimed before its claim starts and after it ends.
    """
    routed = remote_step_callers()
    if isinstance(routed, build_hold.ClaimsUnreadable):
        return routed
    claimed: set[build_hold.ProcessIdentity] = set()
    try:
        for target in target_config.read_targets():
            if not isinstance(target, target_config.SshTarget):
                continue
            paths = claim_state.state_paths(target.name)
            for claim in claim_state.read_claims(paths):
                identity = build_hold.ProcessIdentity(claim.record["pid"], claim.record["proc_start"])
                if build_hold.process_start_time(identity.pid, proc_root) == identity.start_time:
                    claimed.add(identity)
    except claim_state.ClaimStateUnreadable as error:
        return build_hold.ClaimsUnreadable(f"{error.path}: {error}")
    except target_config.ConfigError as error:
        return build_hold.ClaimsUnreadable(str(error))
    return build_hold.LiveClaims(frozenset(claimed | routed), routed - claimed)


def holds_claim(
    process: build_hold.AuditProcess, processes: Mapping[int, build_hold.AuditProcess],
    claimed: frozenset[build_hold.ProcessIdentity],
) -> bool:
    """Find a live claim on this process, an ancestor, or a descendant."""
    if not claimed:
        return False
    if any(item.identity in claimed for item in (process, *build_hold.audit_ancestors(process, processes))):
        return True
    for identity in claimed:
        child = processes.get(identity.pid)
        if (child is not None and child.identity == identity
                and any(parent.identity == process.identity for parent in build_hold.audit_ancestors(child, processes))):
            return True
    return False


def is_outermost_gate(process: build_hold.AuditProcess, ancestors: Sequence[build_hold.AuditProcess]) -> bool:
    """A gate with no gate above it owns its whole process family."""
    return is_waiting_gate(process) and not any(is_waiting_gate(parent) for parent in ancestors)


def is_outermost_drain_gate(process: build_hold.AuditProcess, ancestors: Sequence[build_hold.AuditProcess]) -> bool:
    return (process.pid_namespace is not build_hold.PidNamespaceRelation.DIFFERENT
            and is_outermost_gate(process, ancestors))


def classify_drain_runs(
    processes: Mapping[int, build_hold.AuditProcess],
    admitted: frozenset[build_hold.ProcessIdentity],
    claimed: build_hold.LiveClaims | build_hold.ClaimsUnreadable,
) -> tuple[WaitingRun | WorkingRun, ...] | build_hold.ClaimsUnreadable:
    """Classify each gate by its descendants, reservations, and target claims."""
    if isinstance(claimed, build_hold.ClaimsUnreadable):
        return claimed
    runs: list[WaitingRun | WorkingRun] = []
    ancestors = {pid: build_hold.audit_ancestors(process, processes) for pid, process in processes.items()}
    for process in processes.values():
        if not is_outermost_drain_gate(process, ancestors[process.identity.pid]):
            continue
        owner = build_hold.audit_owner(process, ancestors[process.identity.pid])
        family = [item for item in processes.values()
                  if item.identity == process.identity or process in ancestors[item.identity.pid]]
        identities = {item.identity for item in (*family, *ancestors[process.identity.pid])}
        reason = ("cargo child" if any(build_hold.audit_command(item) in build_hold.CARGO_COMMANDS
                                        for item in family) else
                  "admission reservation" if identities & admitted else
                  "Mac or AWS claim" if holds_claim(process, processes, claimed.identities - claimed.routed) else "")
        if reason:
            runs.append(WorkingRun(process, owner, reason))
        else:
            runs.append(WaitingRun(process, owner))
    return tuple(runs)


def drain_identities(
    proc_root: Path, identity: build_hold.HolderIdentity,
) -> tuple[build_hold.ProcessIdentity, ...]:
    """Keep each run that natedev took, and working gates, CI workers, and builds that the hold could stop.

    A kept run holds natedev until it ends, also between its steps.
    The drain keeps the run and the outermost working process of its step.
    A gate that only waits under no taken run is not kept: it waits for the release like new work.
    """
    processes = build_hold.read_audit_processes(proc_root, build_hold.DRAIN_BUILD_AUDIT)
    if target := hold_target():
        # Keep the run, not only its step runner: each later verify.sh call of a kept run passes the hold.
        if target in ("mac", "mac-linux"):
            from scripts.mac_test import mac_test

            guest = target == "mac-linux"
            direct = tuple(claim for claim in claim_state.read_claims(claim_state.state_paths())
                           if (mac_test.claim_kind(claim.record) is mac_test.MacClaimKind.GUEST) == guest)
            return kept_remote_runs(target, processes, claims=direct)
        return kept_remote_runs(target, processes)
    admission: saved_admission.ServiceState | AdmissionUnreadable
    try:
        admission = admission_state()
    except OSError as error:
        print(f"{error}; the drain keeps every outermost gate and reads runs from BUILDLOG_RUN", file=sys.stderr)
        admission = AdmissionUnreadable(str(error))
    holder = build_hold.Holder(identity.name, datetime.now(timezone.utc), "drain",
                               build_hold.UnknownReleaseEta(), identity.key, words=WordsNotRecorded())
    claims = claimed_processes(proc_root)
    claimed: frozenset[build_hold.ProcessIdentity] = (
        claims.identities if isinstance(claims, build_hold.LiveClaims) else frozenset())
    candidates = {decision.process.identity for decision in
                  decide_builds(processes, (holder,), os.getuid(), os.getpid(), claimed)
                  if isinstance(decision, WouldStopBuild)}
    candidates.update(working_gates(processes, claims, admission if isinstance(admission, AdmissionUnreadable)
                                    else reservation_owners(admission)))
    candidates.update(process.identity for process in processes.values()
                      if process.command == "Runner.Worker"
                      or process.executable == "Runner.Worker"
                      or process.argv and Path(process.argv[0]).name == "Runner.Worker")
    runs = (recorded_runs(candidates, processes) if isinstance(admission, AdmissionUnreadable)
            else taken_runs(admission, proc_root))
    outermost = {candidate for candidate in candidates if not any(
        parent.identity in candidates for parent in build_hold.audit_ancestors(processes[candidate.pid], processes))}
    return tuple(process.identity for process in processes.values()
                 if process.identity in outermost or process.identity in runs)


def wait_for_kept_runs(
    holder: build_hold.Holder, proc_root: Path = build_hold.PROC_ROOT, *,
    sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
) -> int:
    """Wait for the kept identities without stopping any process."""
    heartbeat = clock()
    try:
        while remaining := build_hold.live_kept_runs(holder, proc_root):
            if clock() >= heartbeat:
                print(f"draining: {len(remaining)} runs remain", flush=True)
                heartbeat = clock() + 60
            sleep(1)
    except KeyboardInterrupt:
        print("drain interrupted; the hold remains active", flush=True)
        return 130
    print(f"drained; {hold_target() or 'natedev'} stays held until release", flush=True)
    return 0


def working_gates(
    processes: Mapping[int, build_hold.AuditProcess], claims: build_hold.LiveClaims | build_hold.ClaimsUnreadable,
    admitted: frozenset[build_hold.ProcessIdentity] | AdmissionUnreadable,
) -> tuple[build_hold.ProcessIdentity, ...]:
    """Keep every eligible gate if the drain cannot read work evidence."""
    if isinstance(claims, build_hold.ClaimsUnreadable):
        print(f"claims unreadable: {claims.reason}", file=sys.stderr)
    elif not isinstance(admitted, AdmissionUnreadable) and not isinstance(
            runs := classify_drain_runs(processes, admitted, claims), build_hold.ClaimsUnreadable):
        return tuple(run.process.identity for run in runs if isinstance(run, WorkingRun))
    return tuple(process.identity for process in processes.values()
                 if is_outermost_drain_gate(process, build_hold.audit_ancestors(process, processes)))


def detached_run(
    process: build_hold.AuditProcess, processes: Mapping[int, build_hold.AuditProcess],
) -> DetachedRun | NoDetachedRun | DetachedRunChanged:
    """Find the supervisor by ancestry or the command's recorded environment."""
    lineage = (process, *build_hold.audit_ancestors(process, processes))
    for parent in lineage:
        if (path := detached_run_process.supervisor_record(parent.argv)) is not None:
            return DetachedRun(parent, path if path.is_absolute() else Path(parent.cwd) / path)
    record_path = next((item.environment["UNIT_DETACHED_RECORD"] for item in lineage
                        if item.environment.get("UNIT_DETACHED_RECORD")), "")
    candidates = [Path(record_path)] if record_path else sorted({
        path for item in lineage if item.environment.get("UNIT_RUN_DIR")
        for path in (Path(item.environment["UNIT_RUN_DIR"]) / "detached_runs").glob("*.json")
    })
    for path in candidates:
        try:
            raw = cast(object, json.loads(path.read_text()))
        except FileNotFoundError:
            continue
        if not isinstance(raw, dict):
            continue
        record = cast(dict[str, object], raw)
        pid = record.get("pid")
        if isinstance(pid, int) and pid in processes and (record_path or any(item.identity.pid == pid for item in lineage)):
            return DetachedRun(processes[pid], path)
    return DetachedRunChanged() if record_path else NoDetachedRun()


def supervisor_args(pid: int, proc_root: Path) -> tuple[str, ...]:
    try:
        return tuple(part.decode("utf-8", "replace") for part in
                     (proc_root / str(pid) / "cmdline").read_bytes().split(b"\0") if part)
    except OSError:
        return ()


def supervisor_matches(argv: tuple[str, ...], path: Path, cwd: str) -> bool:
    """Match the supervisor script, verb, and record argument in their argv positions."""
    argument = detached_run_process.waiter_record(argv)
    if argument is None:
        if len(argv) != 4 or Path(argv[1]).name != "detached_runs.py" or argv[2] != "supervise":
            return False
        argument = Path(argv[3])
    record_path = argument if argument.is_absolute() else Path(cwd) / argument
    return record_path.resolve() == path.resolve()


def notice_recipients(
    owner: OwningSession | NoOwningSession, agent: build_hold.RunAgent | build_hold.NoRunAgent,
) -> tuple[str, ...]:
    """Register each notice recipient once, with the Codex address when both identities name the same agent."""
    if isinstance(agent, build_hold.NoRunAgent):
        return (owner.session_id,) if isinstance(owner, OwningSession) else ()
    if isinstance(owner, NoOwningSession):
        return (agent.session_id,)
    if agent.session_id in (owner.session_id, f"codex:{owner.session_id}"):
        return (agent.session_id,)
    return owner.session_id, agent.session_id


def restart_entry(detached: DetachedRun | NoDetachedRun, process: build_hold.AuditProcess,
                  lineage: Sequence[build_hold.AuditProcess], recipients: Sequence[str],
                  proc_root: Path) -> build_hold.ReleaseEntry | NoRunNotice:
    """Read the run name and owner while the process identity is current."""
    from scripts.agents import worker_lifecycle

    if isinstance(detached, NoDetachedRun):
        staff_id = next((value for item in lineage if (value := item.environment.get("BUILDLOG_OWNER_STAFF_ID"))), "")
        session_id = recipients[-1] if recipients else staff_id
        if not session_id:
            return NoRunNotice()
        director_dir = next((value for item in lineage
                             if (value := item.environment.get("UNIT_RUN_DIR") or item.environment.get("UNIT_SESSION_DIR"))), "")
        return {**build_hold.new_entry(session_id, session_id),
                "run": {"id": f"process:{process_record_id(process.identity, stop_boot_id(proc_root))}",
                        "label": stop_command_label(process.argv, process.executable or process.command), "staff_id": staff_id,
                        "director_dir": director_dir}}
    try:
        record = worker_lifecycle.read_json_object(detached.path)
    except (OSError, ValueError) as error:
        print(f"build_hold: could not read stopped run {detached.path}: {error}", file=sys.stderr)
        return NoRunNotice()
    match record:
        case {"run_id": str(run_id), "command": command, "worker": str(worker), "staff_id": str(staff_id),
              "director_dir": str(director_dir), "session_dir": str(session_dir), "pid": int(pid)}:
            if (not run_id or not isinstance(command, list) or detached.path.name != f"{run_id}.json"
                    or pid != detached.supervisor.identity.pid):
                return NoRunNotice()
            session_id = recipients[-1] if recipients else staff_id
            if not session_id:
                return NoRunNotice()
            return {**build_hold.new_entry(session_id, worker or session_id),
                    "run": {"id": run_id, "label": stop_command_label(tuple(cast(list[object], command))),
                            "staff_id": staff_id,
                            "director_dir": director_dir or session_dir}}
        case _:
            return NoRunNotice()


def stop_with_restart_notice(
    build: build_hold.AuditedBuild, holder: build_hold.Holder, proc_root: Path, identity: build_hold.ProcessIdentity,
    entry: build_hold.ReleaseEntry | NoRunNotice, recipients: Sequence[str], stop: Callable[[str], bool],
    register: Callable[[str], str], *, runner_record: str = "",
) -> bool:
    """Save the stop request before signaling and confirm it before release."""
    for recipient in recipients:
        _ = register(recipient)
    with build_hold.release_lock() as held:
        if not any(active.key == holder.key and active.since == holder.since
                   for active in build_hold.home_holds(build_hold.holder_directory()).in_force):
            return False
        request_id = uuid.uuid4().hex if isinstance(entry, dict) else ""
        if request_id:
            build_hold.track_stop_log(held, hold_build_log(holder).name)
        record_build(build, holder, proc_root, "stopped", stopped_run=identity, restart=entry,
                     request_id=request_id, runner_record=runner_record)
        try:
            sent = stop(request_id)
        except ProcessLookupError:
            sent = False
        status = "stopped" if sent else "not_stopped"
        if request_id:
            try:
                build_hold.save_stop_confirmation(held, request_id, status)
            except OSError as error:
                print(f"build_hold: could not save stop confirmation {request_id}: {error}", file=sys.stderr)
        try:
            set_stop_status(holder, build.process.identity, status, request_id=request_id)
        except OSError as error:
            print(f"build_hold: could not update the stop audit for pid {identity.pid}: {error}", file=sys.stderr)
        return sent


def stop_waiting_run(
    run: WaitingRun, holder: build_hold.Holder, processes: Mapping[int, build_hold.AuditProcess], proc_root: Path,
    *, signal_process: Callable[[int, int], None] = os.kill,
    signal_group: Callable[[int, int], None] | None = None,
    supervisor_args: Callable[[int, Path], tuple[str, ...]] = supervisor_args,
) -> StoppedRun | RunIdentityChanged:
    """Check process identities before TERM and record each stopped gate."""
    override_guard.require_shared_state_write(
        Path(__file__), "build_hold/hold_enforcer.py", proc_root, build_hold.holder_directory(),
        build_hold.release_directory(), state_directory(), store.root())
    from scripts.agents import detached_runs

    process = run.process
    identity = process.identity
    holder_directory = build_hold.holder_directory()
    holders = build_hold.home_holds(holder_directory).in_force
    if holder not in holders:
        return RunIdentityChanged(run)

    def kept(candidate: build_hold.AuditProcess) -> bool:
        lineage = build_hold.audit_ancestors(candidate, processes)
        return isinstance(keeping_holder(candidate, lineage, processes, holders), build_hold.Holder)

    def supervisor_is_current(run: DetachedRun) -> bool:
        supervisor = run.supervisor.identity
        return (build_hold.process_start_time(supervisor.pid, proc_root) == supervisor.start_time
                and supervisor_matches(supervisor_args(supervisor.pid, proc_root), run.path, run.supervisor.cwd))

    if kept(process):
        return RunIdentityChanged(run)
    if build_hold.process_start_time(identity.pid, proc_root) != identity.start_time:
        return RunIdentityChanged(run)
    detached = detached_run(process, processes)
    if isinstance(detached, DetachedRunChanged):
        return RunIdentityChanged(run)
    if isinstance(detached, DetachedRun):
        override_guard.require_shared_state_write(Path(__file__), "build_hold/hold_enforcer.py", detached.path)
        if kept(detached.supervisor) or not supervisor_is_current(detached):
            return RunIdentityChanged(run)
    classification: build_hold.BuildClass = "other_session" if isinstance(run.owner, OwningSession) else "no_session"
    build = build_hold.AuditedBuild(process, run.owner, classification, ())
    reason = f"stopped for {holder.purpose}; run again after the release"

    def gate_is_current() -> bool:
        return build_hold.process_start_time(identity.pid, proc_root) == identity.start_time

    def verify_gate(run: DetachedRun) -> bool:
        if build_hold.home_holds(holder_directory).in_force != holders:
            return False
        if not gate_is_current() or not supervisor_is_current(run) or kept(process) or kept(run.supervisor):
            return False
        if signal_group is None:
            return True
        command = detached_runs.command_group(run.path)
        return command is not None and build_hold.process_start_time(command.group, proc_root) == command.started

    ancestors = build_hold.audit_ancestors(process, processes)
    recipients = notice_recipients(run.owner, build_hold.run_agent(process, ancestors))
    entry = restart_entry(detached, process, (process, *ancestors), recipients, proc_root)
    target = hold_target()
    step_only = bool(target) and step_runs_again(process, processes)
    if step_only:
        # The run asks the queue for the step again and waits for the release, so it needs no restart notice.
        entry, recipients = NO_RUN_NOTICE, ()
    elif isinstance(detached, DetachedRun) and isinstance(entry, dict):
        recipients = (entry["session_id"],)

    def stop(request_id: str) -> bool:
        if target and identity not in remote_runners(target):
            return False
        if step_only:
            # Stop only the step runner on the held target; the run and its steps on other machines go on.
            if not gate_is_current():
                return False
            stop_step_runner(identity, proc_root, signal_process=signal_process)
            return True
        if isinstance(detached, DetachedRun):
            supervised = detached
            return detached_runs.stop_command(
                supervised.path, reason, check=lambda: verify_gate(supervised), verify_waiter=False,
                signal_group=signal_group, hold_request_id=request_id)
        if not gate_is_current():
            return False
        signal_process(identity.pid, signal.SIGTERM)
        return True

    runner_record = str(detached.path.resolve()) if isinstance(detached, DetachedRun) else ""
    if not stop_with_restart_notice(build, holder, proc_root, identity, entry, recipients, stop,
                                    build_hold.register_wait, runner_record=runner_record):
        return RunIdentityChanged(run)
    if isinstance(detached, NoDetachedRun) and not step_only:
        for item in processes.values():
            if (process in build_hold.audit_ancestors(item, processes)
                    and not isinstance(keeping_holder(item, build_hold.audit_ancestors(item, processes),
                                                      processes, holders), build_hold.Holder)
                    and build_hold.process_start_time(item.identity.pid, proc_root) == item.identity.start_time):
                try:
                    signal_process(item.identity.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
    return StoppedRun(run)


def clear_queued_runs(proc_root: Path) -> None:
    """Stop existing gates outside the hold's allow rules."""
    try:
        processes = read_processes(proc_root, os.getuid())
        claims = build_hold.LiveClaims(frozenset()) if hold_target() else claimed_processes(proc_root)
    except (OSError, ValueError) as error:
        print(f"Clear unavailable: {error}", file=sys.stderr)
        return
    if isinstance(claims, build_hold.ClaimsUnreadable):
        print(f"claims unreadable; clear waits: {claims.reason}", file=sys.stderr)
        return
    holders = build_hold.home_holds(build_hold.holder_directory()).in_force
    before = {holder.key: read_clear_cutoff(holder) for holder in holders} if hold_target() else None
    stop_queued_runs(processes, holders, os.getuid(), os.getpid(), claims.identities, proc_root, before=before)


def stop_queued_runs(
    processes: Mapping[int, build_hold.AuditProcess], holders: Sequence[build_hold.Holder],
    uid: int, enforcer_pid: int, claimed: frozenset[build_hold.ProcessIdentity], proc_root: Path, *,
    before: Mapping[str, int] | None = None,
    stopped: set[build_hold.ProcessIdentity] | None = None,
    signal_process: Callable[[int, int], None] = os.kill,
) -> None:
    """Apply the clear rule after checking claims and the current holder set."""
    target = hold_target()
    try:
        selected = remote_runners(target) if target else None
    except (OSError, ValueError) as error:
        print(f"{target} work is unreadable; clear waits: {error}", file=sys.stderr)
        return
    # Skip the judgment when nothing can stop. A direct clear (None) stops gates of any age.
    # A drain has the cutoff 0, so nothing can stop.
    latest_cutoff = math.inf if before is None else max(before.values(), default=0)
    if not any(process.uid == uid and int(process.identity.start_time) < latest_cutoff
               and (stopped is None or process.identity not in stopped)
               and (is_waiting_gate(process) if selected is None else process.identity in selected)
               for process in processes.values()):
        return
    for decision in decide_builds(processes, holders, uid, enforcer_pid, claimed, drain=True, selected=selected):
        if (not isinstance(decision, WouldStopBuild)
                or not target
                and not is_outermost_gate(decision.process, build_hold.audit_ancestors(decision.process, processes))):
            continue
        identity = decision.process.identity
        if stopped is not None and identity in stopped:
            continue
        if before is not None and int(identity.start_time) >= before[decision.holder.key]:
            continue
        current = build_hold.home_holds(build_hold.holder_directory()).in_force
        if current != tuple(holders):
            return
        result = stop_waiting_run(WaitingRun(decision.process, decision.owner), decision.holder, processes, proc_root,
                                  signal_process=signal_process)
        if isinstance(result, StoppedRun) and stopped is not None:
            stopped.add(identity)
        label = "stopped" if isinstance(result, StoppedRun) else "skipped"
        print(f"{label}: pid {identity.pid}", flush=True)


@dataclass(frozen=True)
class AllowedBuild:
    process: build_hold.AuditProcess
    owner: OwningSession | NoOwningSession
    reason: str


@dataclass(frozen=True)
class KeptBuild:
    process: build_hold.AuditProcess
    owner: OwningSession | NoOwningSession
    holder: build_hold.Holder

    @property
    def reason(self) -> str:
        return f"kept by {self.holder.name}, with PID and start time checked"


@dataclass(frozen=True)
class WouldStopBuild:
    process: build_hold.AuditProcess
    owner: OwningSession | NoOwningSession
    reason: str
    holder: build_hold.Holder
    stop_root: build_hold.AuditProcess


BuildDecision = AllowedBuild | KeptBuild | WouldStopBuild


@dataclass(frozen=True)
class NotKept:
    """No holder keeps this process, its family, or its step controller."""


def keeping_holder(
    process: build_hold.AuditProcess, ancestors: Sequence[build_hold.AuditProcess],
    processes: Mapping[int, build_hold.AuditProcess], holders: Sequence[build_hold.Holder],
) -> build_hold.Holder | NotKept:
    """Protect kept processes, their ancestors, their descendants, and their step controllers."""
    lineage = (process, *ancestors)
    for item in (process, *ancestors):
        call_id = item.environment.get("BUILDLOG_CALL_ID", "")
        if not call_id:
            continue
        record = step_record.read(call_id)
        if isinstance(record, step_record.StepRecord):
            controller = processes.get(record.pid)
            if (controller is not None and controller.uid == process.uid
                    and controller.identity == build_hold.ProcessIdentity(record.pid, record.proc_start)):
                lineage += (controller, *build_hold.audit_ancestors(controller, processes))
    for holder in holders:
        if any(item.identity in holder.keep for item in lineage):
            return holder
        for kept in holder.keep:
            child = processes.get(kept.pid)
            if (child is not None and child.identity == kept
                    and process in build_hold.audit_ancestors(child, processes)):
                return holder
    return NotKept()


def state_directory() -> Path:
    if target := hold_target():
        return target_directory(target) / "enforcer"
    return Path(os.environ.get("BUILD_HOLD_ENFORCER_DIR", str(Path.home() / DEFAULT_STATE_DIRECTORY)))


def clear_cutoff_path(key: str, since: datetime) -> Path:
    hold_id = hashlib.sha256(json.dumps([key, since.isoformat()]).encode()).hexdigest()
    return state_directory() / "clear-cutoffs" / f"{hold_id}.json"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def end_release(holder_directory: Path, key: str, now: datetime) -> str:
    """Release one hold only when its end time is at or before `now`."""
    return build_hold.release_cycle(holder_directory, key, ended_by=now)


def end_holds_at_end_time(
    holders: Sequence[build_hold.Holder], holder_directory: Path, retry_after: dict[str, datetime], *,
    release: Callable[[Path, str, datetime], str],
    send: Callable[[str, str], build_hold.HolderMessageSent | build_hold.HolderMessageFailed],
    clock: Callable[[], datetime],
) -> None:
    """End each hold at its stated end time and tell its holder. Retry a failed release after 60 seconds."""
    now = clock()
    for holder in holders:
        end = holder.release
        if (not isinstance(end, build_hold.KnownReleaseEta) or not build_hold.release_overdue(end, now)
                or (holder.key in retry_after and now < retry_after[holder.key])):
            continue
        try:
            result = release(holder_directory, holder.key, now)
        except (OSError, ValueError) as error:
            retry_after[holder.key] = now + timedelta(seconds=60)
            line = " ".join(f"build_hold: could not end the hold of {holder.name}: {error}".splitlines())
            print(line, file=sys.stderr, flush=True)
            continue
        _ = retry_after.pop(holder.key, None)
        if not result.startswith("released"):
            continue
        try:
            target = hold_target() or "natedev"
            text = (f"Your {target} hold for {holder.purpose} ended at its end time "
                    + f"{build_hold.release_eta_text(end)}. New {target} work may start.")
            sent = send(holder.key, text)
        except Exception as error:
            sent = build_hold.HolderMessageFailed(str(error))
        if isinstance(sent, build_hold.HolderMessageFailed):
            line = " ".join(f"build_hold: could not tell {holder.name}: {sent.reason}".splitlines())
            print(line, file=sys.stderr, flush=True)


def record_clear_cutoff(identity: build_hold.HolderIdentity, since: datetime) -> None:
    """Save the boot-relative cutoff before publishing the clear hold."""
    before = time.clock_gettime_ns(time.CLOCK_BOOTTIME) * os.sysconf("SC_CLK_TCK") // 1_000_000_000
    path = clear_cutoff_path(identity.key, since)
    override_guard.require_shared_state_write(Path(__file__), "build_hold/hold_enforcer.py", path)
    write_text_atomic(path, json.dumps({"boot_id": boot_identity(), "before": before}) + "\n")


def read_clear_cutoff(holder: build_hold.Holder) -> int:
    """Leave gates waiting if the cutoff is missing, invalid, or from another boot."""
    try:
        raw = cast(object, json.loads(clear_cutoff_path(holder.key, holder.since).read_text()))
        if isinstance(raw, dict):
            record = cast(dict[str, object], raw)
            before = record.get("before")
            if (record.get("boot_id") == boot_identity()
                    and type(before) is int and before >= 0):
                return before
    except (OSError, ValueError):
        pass
    return 0


def read_processes(
    proc_root: Path, uid: int, cgroup_root: Path = build_hold.SYSTEM_CGROUP_ROOT,
) -> dict[int, build_hold.AuditProcess]:
    """Include call-id processes even when their names are not build commands."""
    processes = build_hold.read_audit_processes(proc_root, build_hold.HoldBuildCandidates(uid), cgroup_root)
    for pid, process in tuple(processes.items()):
        if process.uid != uid or process.argv:
            continue
        directory = proc_root / str(pid)
        try:
            environment = dict(part.decode("utf-8", "replace").split("=", 1) for part in
                               (directory / "environ").read_bytes().split(b"\0") if b"=" in part)
        except OSError:
            continue
        process = replace(process, environment=environment)
        if environment.get("BUILDLOG_CALL_ID"):
            try:
                argv = tuple(part.decode("utf-8", "replace") for part in
                             (directory / "cmdline").read_bytes().split(b"\0") if part)
                cwd = str((directory / "cwd").readlink())
            except OSError:
                argv, cwd = (), ""
            process = replace(process, argv=argv, cwd=cwd)
        processes[pid] = process
    return processes


def python_target(arguments: tuple[str, ...]) -> tuple[str, ...]:
    """Read the Python entry point, not arguments passed to another script."""
    skip_value = False
    for index, argument in enumerate(arguments):
        if skip_value:
            skip_value = False
        elif argument in {"-W", "-X", "--check-hash-based-pycs"}:
            skip_value = True
        elif argument == "--":
            return arguments[index + 1:]
        elif argument in {"-m", "-c"} or not argument.startswith("-"):
            return arguments[index:]
        elif argument.startswith("-m"):
            return ("-m", argument[2:], *arguments[index + 1:])
    return ()


SHELLS = frozenset({"bash", "sh", "dash", "zsh"})
VERIFY_STEPS = frozenset({"check", "test", "lint", "doc", "example", "build", "final", "example-test"})


def verify_arguments(argv: tuple[str, ...]) -> tuple[str, ...]:
    """Find the verify.sh entry point and its arguments."""
    if not argv:
        return ()
    program = Path(argv[0]).name
    if program == "verify.sh":
        return argv
    if program in SHELLS:
        for index, argument in enumerate(argv[1:], 1):
            if argument in {"-c", "-lc", "-ic"}:
                break
            if not argument.startswith("-"):
                return argv[index:] if Path(argument).name == "verify.sh" else ()
    return ()


def stop_command_label(command: tuple[object, ...], executable: str = "") -> str:
    """Use a program name and a known step in a stop notice."""
    if not all(isinstance(word, str) for word in command):
        return "build or test"
    argv = cast(tuple[str, ...], command)
    verify = verify_arguments(argv)
    if verify:
        label = "verify.sh"
        if len(verify) < len(argv):
            label = f"{Path(argv[0]).name} {label}"
        if len(verify) > 1 and verify[1] in VERIFY_STEPS:
            label += f" {verify[1]}"
        return label
    program = executable or (Path(argv[0]).name if argv else "")
    if program == "cargo":
        step = cargo_subcommand(argv[1:])
        if step in CARGO_BUILD_VERBS:
            return f"cargo {step}"
    if re.fullmatch(r"python(?:[0-9.]+)?", program):
        target = python_target(argv[1:])
        if target[:2] in (("-m", "unittest"), ("-m", "pytest")):
            return f"{program} {target[1]}"
    if re.fullmatch(r"[A-Za-z0-9._-]+", program):
        return program
    return "build or test"


def is_waiting_gate(process: build_hold.AuditProcess) -> bool:
    if verify_arguments(process.argv) or starts_suite_runner(process.argv):
        return True
    if process.argv and Path(process.argv[0]).name.startswith("python"):
        return starts_suite_runner(python_target(process.argv[1:]))
    return False


def is_build(process: build_hold.AuditProcess) -> bool:
    names = {process.executable, Path(process.argv[0]).name if process.argv else process.command}
    if "cargo" in names:
        return cargo_subcommand(process.argv[1:]) in CARGO_BUILD_VERBS
    if "rustc" in names:
        arguments = process.argv[1:]
        if arguments and arguments[0].startswith("+"):
            arguments = arguments[1:]
        if arguments in {("-vV",), ("-V",), ("--version",)}:
            return False
    if names & ((build_hold.AUDIT_COMMANDS - {"cargo"}) | {"clippy-driver", "pytest", "py.test", "basedpyright"} | SUITE_RUNNERS):
        return True
    if "rust-analyzer" in names:
        # Ownership needs ancestors, so it is checked by decide_builds.
        return True
    if any(name.startswith("python") for name in names):
        if any(Path(name).match("test_*.py") for name in names):
            return True
        target = python_target(process.argv[1:])
        return (target[:2] in {("-m", "unittest"), ("-m", "pytest")}
                or starts_suite_runner(target)
                or bool(target) and (Path(target[0]).name in {"pytest", "py.test", "basedpyright"}
                                     or Path(target[0]).match("test_*.py")))
    if names & {"node", "nodejs"}:
        return any(Path(argument).name in {"basedpyright", "basedpyright.js"} for argument in process.argv[1:])
    if names & SHELLS:
        if any(Path(name).match("test_*.sh") for name in names):
            return True
        for argument in process.argv[1:]:
            if argument in {"-c", "-lc", "-ic"}:
                return False
            if not argument.startswith("-"):
                return Path(argument).match("test_*.sh")
    return False


def is_build_like(process: build_hold.AuditProcess) -> bool:
    return bool(process.environment.get("BUILDLOG_CALL_ID")) or is_build(process) or is_waiting_gate(process)


def is_sccache_server(process: build_hold.AuditProcess) -> bool:
    names = {process.executable, Path(process.argv[0]).name if process.argv else process.command}
    return "sccache" in names and (
        any(argument in {"--start-server", "--server", "server"} for argument in process.argv[1:])
        or process.environment.get("SCCACHE_START_SERVER", "") in {"1", "true"}
        or process.environment.get("SCCACHE_SERVER", "") in {"1", "true"})


def protected_reason(
    process: build_hold.AuditProcess, ancestors: Sequence[build_hold.AuditProcess],
    owner: OwningSession | NoOwningSession,
    holders: Sequence[build_hold.Holder], enforcer_ancestors: frozenset[build_hold.ProcessIdentity],
    *, drain: bool = False, selected: bool = False,
) -> str:
    if process.identity in enforcer_ancestors:
        return "enforcer or its ancestor"
    if build_hold.owner_is_sole_holder(owner, holders):
        return "owned by the sole in-force holder"
    call_id = process.environment.get("BUILDLOG_CALL_ID", "")
    if call_id and not selected:
        record = step_record.read(call_id)
        if isinstance(record, step_record.StepRecord):
            if process.identity == build_hold.ProcessIdentity(record.pid, record.proc_start):
                return f"step {call_id} controller stays alive to route the step"
            if record.state != step_record.StepState.ON_NATEDEV:
                return f"step {call_id} is {record.state.value}"
        # Missing, stale and unreadable records grant no permission.
        return ""
    if not selected and is_waiting_gate(process):
        return "" if drain else "verify.sh or a suite runner waits at its own hold gate"
    if any(is_sccache_server(item) for item in (process, *ancestors)):
        return "sccache server compiles for the holder too"
    from scripts.build_queue.named_machines import user_terminal

    if user_terminal((build_hold.audit_command(item), item.environment, item.tty_nr != 0 or item.desktop_app)
                     for item in (process, *ancestors)):
        return "user terminal or desktop app, with no agent ancestor or session marker"
    return ""


def gate_job_root(
    process: build_hold.AuditProcess, ancestors: Sequence[build_hold.AuditProcess],
) -> build_hold.AuditProcess:
    """Stop the waiting gate's job while the gate stays alive."""
    for child, parent in zip((process, *ancestors), ancestors):
        if is_waiting_gate(parent):
            return child
    return process


def decide_builds(
    processes: Mapping[int, build_hold.AuditProcess], holders: Sequence[build_hold.Holder],
    uid: int, enforcer_pid: int, claimed: frozenset[build_hold.ProcessIdentity],
    *, drain: bool = False, selected: Collection[build_hold.ProcessIdentity] | None = None,
) -> tuple[BuildDecision, ...]:
    protected: frozenset[build_hold.ProcessIdentity] = frozenset()
    if enforcer_pid in processes:
        enforcer = processes[enforcer_pid]
        protected = frozenset(item.identity for item in (enforcer, *build_hold.audit_ancestors(enforcer, processes)))
    decisions: list[BuildDecision] = []
    matching = [process for process in processes.values() if process.uid == uid
                and (is_build_like(process) if selected is None else process.identity in selected)]
    for process in sorted(matching, key=lambda item: (len(build_hold.audit_ancestors(item, processes)), item.identity.pid)):
        ancestors = build_hold.audit_ancestors(process, processes)
        owner = build_hold.audit_owner(process, ancestors)
        names = {process.executable, Path(process.argv[0]).name if process.argv else process.command}
        if (not process.environment.get("BUILDLOG_CALL_ID") and "rust-analyzer" in names
                and isinstance(owner, NoOwningSession)):
            continue
        reason = ("holds a live Mac or AWS claim" if holds_claim(process, processes, claimed)
                  else protected_reason(process, ancestors, owner, holders, protected, drain=drain,
                                        selected=selected is not None))
        if reason or not holders:
            decisions.append(AllowedBuild(process, owner, reason or "no hold is in force"))
            continue
        kept = keeping_holder(process, ancestors, processes, holders)
        if isinstance(kept, build_hold.Holder):
            decisions.append(KeptBuild(process, owner, kept))
            continue
        owner_key = build_hold.holder_path(Path(), build_hold.holder_of(owner.session_id).key).name if isinstance(owner, OwningSession) else ""
        blocking = [holder for holder in holders if holder.key != owner_key] or list(holders)
        holder = min(blocking, key=lambda item: item.since)
        decisions.append(WouldStopBuild(process, owner, f"test or build outside {holder.name}'s hold for {holder.purpose}",
                                       holder, gate_job_root(process, ancestors)))
    return tuple(decisions)


def hold_build_log(holder: build_hold.Holder) -> Path:
    hold_id = hashlib.sha256(json.dumps([holder.key, holder.since.isoformat()]).encode()).hexdigest()
    return store.root() / store.host_name() / f"hold-builds-{hold_id}.jsonl"


def set_stop_status(holder: build_hold.Holder, identity: build_hold.ProcessIdentity,
                    status: build_hold.StopStatus, *, request_id: str = "") -> None:
    """Complete or cancel the durable stop request under its existing log lock."""
    path = hold_build_log(holder)
    with path.with_suffix(".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lines: list[str] = []
        for line in path.read_text().splitlines():
            entry = cast(dict[str, object], json.loads(line))
            if (entry.get("pid") == identity.pid and entry.get("proc_start") == identity.start_time
                    and entry.get("stop_status") == "requested"
                    and entry.get("stop_request_id", "") == request_id):
                entry["stop_status"] = status
                entry["action"] = status
            lines.append(json.dumps(entry))
        write_text_atomic(path, "\n".join(lines) + "\n")


def stop_boot_id(proc_root: Path) -> str:
    try:
        return boot_identity(proc_root)
    except (OSError, ValueError):
        return ""


def process_record_id(identity: build_hold.ProcessIdentity, boot: str) -> str:
    return hashlib.sha256(json.dumps([boot, str(identity.pid), identity.start_time]).encode()).hexdigest()


def record_build(
    build: build_hold.AuditedBuild, holder: build_hold.Holder, proc_root: Path,
    action: Literal["audit", "stopped"],
    *, stopped_run: build_hold.ProcessIdentity | NoStoppedRun = NO_STOPPED_RUN,
    restart: build_hold.ReleaseEntry | NoRunNotice = NO_RUN_NOTICE,
    request_id: str = "", runner_record: str = "",
) -> None:
    """Audit and enforcement use the same permanent log and append writer."""
    boot = stop_boot_id(proc_root)
    identity = build.process.identity
    build_id = process_record_id(identity, boot)
    host = store.host_name()
    path = hold_build_log(holder)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep duplicate reads and the shared append in one lock, without nesting the append writer's file lock.
    with path.with_suffix(".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            lines = path.read_text().splitlines()
        except FileNotFoundError:
            lines = []
        for line in lines:
            value = cast(object, json.loads(line))
            if isinstance(value, dict):
                row = cast(dict[str, object], value)
                if not request_id and row.get("id") == build_id and row.get("action", "audit") == action:
                    return
        entry: dict[str, object] = {
            "kind": "hold_build", "v": 1, "id": build_id, "at": store.utc_iso(time.time()), "host": host,
            "hold_key": holder.key, "hold_since": holder.since.isoformat(), "boot_id": boot,
            "pid": identity.pid, "proc_start": identity.start_time, "class": build.classification,
            "session": build.owner.session_id if isinstance(build.owner, OwningSession) else "",
            "command": shlex.join(build.process.argv) or build.process.command, "cwd": build.process.cwd,
            "action": action, "call_id": build.process.environment.get("BUILDLOG_CALL_ID", ""),
        }
        if isinstance(stopped_run, build_hold.ProcessIdentity):
            entry["stopped_run"] = {"pid": stopped_run.pid, "proc_start": stopped_run.start_time}
            entry["stop_status"] = "requested"
        if isinstance(restart, dict):
            entry["restart"] = restart
        if request_id:
            entry["stop_request_id"] = request_id
            if runner_record:
                entry["runner_record"] = runner_record
        store.append_line(path, entry)


def refusal_line(build: WouldStopBuild) -> str:
    return (f"natedev builds and tests are held by {build.holder.name} for {build.holder.purpose}; "
            "this run was stopped. You get a notice at the release; run it again then.\n")


def write_refusal(proc_root: Path, build: WouldStopBuild) -> None:
    """Best effort only; never wait on a full stderr pipe."""
    try:
        descriptor = os.open(proc_root / str(build.process.identity.pid) / "fd/2", os.O_WRONLY | os.O_NONBLOCK | os.O_APPEND)
        try:
            _ = os.write(descriptor, refusal_line(build).encode())
        finally:
            os.close(descriptor)
    except (OSError, ValueError):
        pass


class StopBuildsAndTests:
    def __init__(
        self, proc_root: Path, *, signal_process: Callable[[int, int], None] = os.kill,
        clock: Callable[[], float] = time.monotonic,
        register: Callable[[str], str] = build_hold.register_wait,
    ) -> None:
        self.proc_root: Path = proc_root
        self.signal_process: Callable[[int, int], None] = signal_process
        self.clock: Callable[[], float] = clock
        self.terminating: dict[build_hold.ProcessIdentity, float] = {}
        self.register: Callable[[str], str] = register

    def signal_if_current(self, identity: build_hold.ProcessIdentity, signum: int) -> bool:
        if build_hold.process_start_time(identity.pid, self.proc_root) != identity.start_time:
            return False
        try:
            self.signal_process(identity.pid, signum)
            return True
        except ProcessLookupError:
            return False

    def kill_survivors(self, processes: Mapping[int, build_hold.AuditProcess],
                       holders: Sequence[build_hold.Holder], enforcer_pid: int,
                       claimed: frozenset[build_hold.ProcessIdentity]) -> None:
        if not self.terminating:
            return
        now = self.clock()
        enforcer = processes.get(enforcer_pid)
        protected: set[build_hold.ProcessIdentity] = {item.identity for item in (enforcer, *build_hold.audit_ancestors(enforcer, processes))} if enforcer else set()
        for identity, deadline in tuple(self.terminating.items()):
            process = processes.get(identity.pid)
            ancestors = build_hold.audit_ancestors(process, processes) if process is not None else ()
            owner = build_hold.audit_owner(process, ancestors) if process is not None else NoOwningSession()
            # A route change cannot cancel termination of an old process.
            if (not holders or identity in protected or build_hold.owner_is_sole_holder(owner, holders)
                    or process is not None and holds_claim(process, processes, claimed)
                    or process is not None and isinstance(
                        keeping_holder(process, ancestors, processes, holders), build_hold.Holder)):
                del self.terminating[identity]
                continue
            if now >= deadline:
                _ = self.signal_if_current(identity, signal.SIGKILL)
                del self.terminating[identity]

    def stop(self, build: WouldStopBuild, processes: Mapping[int, build_hold.AuditProcess],
             holders: Sequence[build_hold.Holder], enforcer_pid: int,
             claimed: frozenset[build_hold.ProcessIdentity]) -> None:
        root = build.stop_root
        if (root.identity in self.terminating or holds_claim(root, processes, claimed)
                or isinstance(keeping_holder(root, build_hold.audit_ancestors(root, processes), processes, holders), build_hold.Holder)):
            return
        ancestors = build_hold.audit_ancestors(build.process, processes)
        if isinstance(keeping_holder(build.process, ancestors, processes, holders), build_hold.Holder):
            return
        # An ancestor can exit or a PID can be reused after the table read.
        if any(build_hold.process_start_time(item.identity.pid, self.proc_root) != item.identity.start_time
               for item in (build.process, *ancestors)):
            return
        write_refusal(self.proc_root, build)
        classification: build_hold.BuildClass = "other_session" if isinstance(build.owner, OwningSession) else "no_session"
        audited = build_hold.AuditedBuild(build.process, build.owner, classification, ())
        agent = build_hold.run_agent(build.process, ancestors)
        recipients = notice_recipients(build.owner, agent)
        def stop_family(_request_id: str) -> bool:
            return self.stop_family(root, processes, holders, enforcer_pid, claimed)

        try:
            detached = detached_run(build.process, processes)
        except (OSError, ValueError) as error:
            print(f"build_hold: could not identify a detached run: {error}", file=sys.stderr)
            detached = NoDetachedRun()
        if isinstance(detached, DetachedRun):
            supervisor = detached.supervisor
            if (build_hold.process_start_time(supervisor.identity.pid, self.proc_root) != supervisor.identity.start_time
                    or not supervisor_matches(supervisor_args(supervisor.identity.pid, self.proc_root), detached.path, supervisor.cwd)):
                detached = NoDetachedRun()
        entry = restart_entry(detached if isinstance(detached, DetachedRun) else NoDetachedRun(),
                              root, (build.process, *ancestors), recipients, self.proc_root)
        if isinstance(detached, DetachedRun) and isinstance(entry, dict):
            recipients = (entry["session_id"],)
        _ = stop_with_restart_notice(audited, build.holder, self.proc_root, root.identity,
                                     entry, recipients, stop_family, self.register)

    def stop_family(self, root: build_hold.AuditProcess, processes: Mapping[int, build_hold.AuditProcess],
                    holders: Sequence[build_hold.Holder], enforcer_pid: int,
                    claimed: frozenset[build_hold.ProcessIdentity]) -> bool:
        # Include all descendants, not only compilers. Parents precede their children.
        children: dict[int, list[build_hold.AuditProcess]] = {}
        for process in processes.values():
            children.setdefault(process.parent_pid, []).append(process)
        protected: frozenset[build_hold.ProcessIdentity] = frozenset()
        if enforcer_pid in processes:
            enforcer = processes[enforcer_pid]
            protected = frozenset(item.identity for item in (enforcer, *build_hold.audit_ancestors(enforcer, processes)))
        pending = [root]
        seen: set[build_hold.ProcessIdentity] = set()
        stopped = False
        while pending:
            process = pending.pop(0)
            if process.identity in seen or process.uid != root.uid:
                continue
            seen.add(process.identity)
            parents = build_hold.audit_ancestors(process, processes)
            owner = build_hold.audit_owner(process, parents)
            if holds_claim(process, processes, claimed):
                continue
            if protected_reason(process, parents, owner, holders, protected):
                continue
            if isinstance(keeping_holder(process, parents, processes, holders), build_hold.Holder):
                continue
            if process.identity not in self.terminating and self.signal_if_current(process.identity, signal.SIGTERM):
                self.terminating[process.identity] = self.clock() + TERM_GRACE_SECONDS
                stopped = True
            pending.extend(child for child in children.get(process.identity.pid, [])
                           if int(child.identity.start_time) >= int(process.identity.start_time))
        return stopped


def start() -> None:
    """Keep an active unit; otherwise start the service or one detached fallback."""
    script = Path(__file__).resolve()
    python = str(script.parents[1] / "lib/py")
    target = hold_target()
    unit = f"build-hold-enforcer-{target}" if target else "build-hold-enforcer"
    command = [python, str(script), "run"]
    if target:
        command.extend(("--target", target))
    if shutil.which("systemctl"):
        try:
            active = subprocess.run(["systemctl", "--user", "is-active", unit],
                                    capture_output=True, text=True, timeout=5)
            if active.returncode == 0 or active.stdout.strip() == "activating":
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
    bus = bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS")) or (Path(os.environ.get("XDG_RUNTIME_DIR", "/nonexistent")) / "bus").exists()
    if bus and shutil.which("systemd-run"):
        try:
            launched = subprocess.run([
                "systemd-run", "--user", f"--unit={unit}", "--collect", "--", *command,
            ], capture_output=True, text=True, timeout=5)
            if launched.returncode == 0:
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
    _ = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)


def run(
    proc_root: Path, holder_directory: Path, directory: Path, *,
    uid: int, enforcer_pid: int,
    stopper: StopBuildsAndTests, sleep: Callable[[float], None] = time.sleep,
    cgroup_root: Path = build_hold.SYSTEM_CGROUP_ROOT,
    send: Callable[[str, str], build_hold.HolderMessageSent | build_hold.HolderMessageFailed] = build_hold.send_holder_message,
    release: Callable[[Path, str, datetime], str] = end_release,
    clock: Callable[[], datetime] = utc_now,
) -> int:
    override_guard.require_shared_state_write(
        Path(__file__), "build_hold/hold_enforcer.py", proc_root, holder_directory, directory,
        build_hold.release_directory(), store.root())
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "run.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        claims_unreadable = False
        cleared: set[build_hold.ProcessIdentity] = set()
        # The former overdue notice kept its records here.
        shutil.rmtree(directory / "overdue-notices", ignore_errors=True)
        retry_after: dict[str, datetime] = {}
        while True:
            holders = build_hold.home_holds(holder_directory).in_force
            if not holders:
                return 0
            end_holds_at_end_time(holders, holder_directory, retry_after, release=release, send=send, clock=clock)
            holders = build_hold.home_holds(holder_directory).in_force
            if not holders:
                return 0
            processes = read_processes(proc_root, uid, cgroup_root)
            target = hold_target()
            claims = build_hold.LiveClaims(frozenset()) if target else claimed_processes(proc_root)
            if isinstance(claims, build_hold.ClaimsUnreadable):
                if not claims_unreadable:
                    print(f"claims unreadable; enforcement waits: {claims.reason}", file=sys.stderr)
                claims_unreadable = True
                sleep(1)
                continue
            if claims_unreadable:
                print("claims readable; enforcement resumes", file=sys.stderr)
            claims_unreadable = False
            claimed = claims.identities
            before = {holder.key: read_clear_cutoff(holder) for holder in holders}
            stop_queued_runs(processes, holders, uid, enforcer_pid, claimed, proc_root,
                             before=before, stopped=cleared, signal_process=stopper.signal_process)
            if target:
                sleep(1)
                continue
            stopper.kill_survivors(processes, holders, enforcer_pid, claimed)
            for decision in decide_builds(processes, holders, uid, enforcer_pid, claimed):
                if isinstance(decision, WouldStopBuild):
                    # Recheck the holder set in case a release or another hold followed the table read.
                    current_holders = build_hold.home_holds(holder_directory).in_force
                    if not current_holders:
                        return 0
                    current = decision if current_holders == holders else next(
                        item for item in decide_builds(processes, current_holders, uid, enforcer_pid, claimed)
                        if item.process.identity == decision.process.identity)
                    if isinstance(current, WouldStopBuild):
                        stopper.stop(current, processes, current_holders, enforcer_pid, claimed)
            sleep(1)


def decision_lines(decisions: Sequence[BuildDecision]) -> list[str]:
    lines: list[str] = []
    for decision in decisions:
        label = "would stop" if isinstance(decision, WouldStopBuild) else "kept" if isinstance(decision, KeptBuild) else "allowed"
        owner = decision.owner.session_id if isinstance(decision.owner, OwningSession) else "no session"
        command = shlex.join(decision.process.argv) or decision.process.command
        keep = f"; --keep {decision.process.identity.pid}" if isinstance(decision, WouldStopBuild) else ""
        lines.append(f"{label}: {owner}, pid {decision.process.identity.pid}: {command}; {decision.reason}{keep}")
    return lines


def report(proc_root: Path, directory: Path, *, drain: bool = False) -> list[str]:
    holders = build_hold.home_holds(directory).in_force
    lines = [f"kept by {holder.name}: pid {run.pid}, start {run.start_time}"
             for holder in holders for run in build_hold.live_kept_runs(holder, proc_root)]
    processes = read_processes(proc_root, os.getuid())
    if target := hold_target():
        return lines + decision_lines(decide_builds(
            processes, holders, os.getuid(), os.getpid(), frozenset(), drain=drain, selected=remote_runners(target)))
    claims = claimed_processes(proc_root) if holders else build_hold.LiveClaims(frozenset())
    if isinstance(claims, build_hold.ClaimsUnreadable):
        lines.append(f"claims unreadable: {claims.reason}")
    claimed: frozenset[build_hold.ProcessIdentity] = claims.identities if isinstance(claims, build_hold.LiveClaims) else frozenset()
    return lines + decision_lines(decide_builds(processes, holders, os.getuid(), os.getpid(), claimed, drain=drain))


def scan(proc_root: Path, holder_directory: Path, uid: int, enforcer_pid: int,
         cgroup_root: Path = build_hold.SYSTEM_CGROUP_ROOT) -> None:
    began = time.monotonic()
    holders = build_hold.home_holds(holder_directory).in_force
    processes = read_processes(proc_root, uid, cgroup_root)
    claims = claimed_processes(proc_root) if holders else build_hold.LiveClaims(frozenset())
    if isinstance(claims, build_hold.ClaimsUnreadable):
        print(f"claims unreadable: {claims.reason}")
    claimed: frozenset[build_hold.ProcessIdentity] = claims.identities if isinstance(claims, build_hold.LiveClaims) else frozenset()
    for line in decision_lines(decide_builds(processes, holders, uid, enforcer_pid, claimed)):
        print(line)
    print(f"pass: {time.monotonic() - began:.6f} s; {len(processes)} processes")


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("command", choices=("run", "scan"))
    _ = parser.add_argument("--proc-root", type=Path, default=build_hold.PROC_ROOT)
    _ = parser.add_argument("--target", default="")
    options = parser.parse_args(arguments)
    proc_root = cast(Path, options.proc_root)
    try:
        if cast(str, options.command) == "scan":
            scan(proc_root, build_hold.holder_directory(), os.getuid(), os.getpid())
            return 0
        with ssh_hold_target(cast(str, options.target)):
            return run(proc_root, build_hold.holder_directory(), state_directory(),
                       uid=os.getuid(), enforcer_pid=os.getpid(), stopper=StopBuildsAndTests(proc_root))
    except override_guard.SharedStateWriteRefused as error:
        print(f"hold enforcer: {error}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as error:
        print(f"hold enforcer: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
