#!/usr/bin/env python3
"""Send roster groups a message, with one concurrent delivery per recipient.

  broadcast.py [--here] [--announcement [--unpause]] --from NAME (--all TEXT | --producers TEXT | --showrunners TEXT | [--production SHOWRUNNER] --units TEXT |
                           --agents TEXT | [--of UNIT] --workers TEXT | --top-level TEXT)...

Overlapping groups receive the text of the last selecting flag. The sender is
left out by session or Codex thread identity. Every message names its groups so
recipients know it was sent directly. Use --announcement for a message from
the user. The send passes through pause, batch and review holds. The report
names each session the announcement did not reach. Add --unpause when the user
announces an unpause of all work: each paused or exited producer, showrunner and
unit director restarts before the send. --unpause refuses --production and --of.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Literal, NamedTuple, cast
from uuid import uuid4

MESSAGE = Path(__file__).resolve().parent.parent / "message"
from scripts.message import roster  # noqa: E402
from scripts.herdr.place import HerdrPlace
from scripts.lib import atomic_file, file_lock, names as display_names, peer_reach  # noqa: E402
from scripts.message import send_result, session_send, sessions, unit_labels
from scripts.message.review_hold import SessionMessageKind
from scripts.production import investigation, staff
from scripts.production.development_roles import TEST_KINDS, is_test_kind

SEND = Path(os.environ.get("BROADCAST_SEND") or session_send.SEND_SCRIPT)
AGENTS = Path(__file__).resolve().parents[1] / "agents/shutdown.py"
UNPAUSE_WHY = "nate announced an unpause"
RETRY_LINE = "Retry with: "
PEER_NOTICE = "BROADCAST_NOTICE="
PEER_REPORT_END = "BROADCAST_REPORT_END="
PEER_RETRY_PROOF = "BROADCAST_RETRYABLE="
USAGE = ("usage: broadcast.py [--here] [--announcement [--unpause]] --from <your session> (--all TEXT | --producers TEXT | --showrunners TEXT | [--production SHOWRUNNER] --units TEXT"
         + " | --agents TEXT | [--of UNIT] --workers TEXT | --top-level TEXT)...")
# One relay peaked at 272 MB when measured (2026-10-07), so this many together hold about 6.5 GB.
AT_ONCE = 24


@dataclass(frozen=True)
class AllRoles:
    """Every role in the roster."""


@dataclass(frozen=True)
class Producers:
    """Every producer in the roster."""


@dataclass(frozen=True)
class Showrunners:
    """Every showrunner."""


@dataclass(frozen=True)
class UnitDirectors:
    """Every unit director."""


@dataclass(frozen=True)
class UnitsOfProduction:
    address: str
    production: str


@dataclass(frozen=True)
class ProductionTargetOnPeer:
    target: str


@dataclass(frozen=True)
class Agents:
    """Every worker, staff session, and freestanding session."""


@dataclass(frozen=True)
class Workers:
    """Every worker."""


@dataclass(frozen=True)
class WorkersOfUnit:
    address: str
    unit: str
    machine: str
    native_address: str = ""


@dataclass(frozen=True)
class TopLevel:
    """Claude sessions that receive top-level announcements."""


BroadcastGroup = (AllRoles | Producers | Showrunners | UnitDirectors | UnitsOfProduction | ProductionTargetOnPeer
                  | Agents | Workers | WorkersOfUnit | TopLevel)
Outcome = Literal["sent", "sent (started during the send)", "kept", "held", "skipped", "no live session", "NOT sent", "not reached"]
SENT_AFTER_START = "sent (started during the send)"
NOT_REACHED_SUMMARY = "Sessions not reached - "
NOT_REACHED_STATUS = " - not reached: "
STAFF_PROBLEM = "staff membership: "
FLAGS: dict[str, BroadcastGroup] = {
    "--all": AllRoles(), "--producers": Producers(), "--showrunners": Showrunners(), "--units": UnitDirectors(),
    "--agents": Agents(), "--workers": Workers(), "--top-level": TopLevel(),
    # Internal replay spellings keep unscoped groups independent of earlier scopes.
    "--all-workers": Workers(),
    "--all-units": UnitDirectors(),
}


class AnnouncementGroup(Enum):
    PRODUCERS = "Producers"
    SHOWRUNNERS = "Showrunners"
    UNIT_DIRECTORS = "Unit directors"
    WORKERS = "Workers"
    SESSIONS = "Sessions"


class Recipient(NamedTuple):
    session: str
    address: str = ""
    delivery_id: str = ""
    announcement_group: AnnouncementGroup = AnnouncementGroup.SESSIONS
    announcement_name: str = ""


@dataclass(frozen=True)
class PeerOutput:
    host: str
    line: str
    delivery_id: str = ""
    recovered_proof: bool = False
    session: str = ""
    recover_notices: bool = False


@dataclass(frozen=True)
class GroupWithoutMembers:
    group: BroadcastGroup


@dataclass(frozen=True)
class OmittedSessions:
    count: int


@dataclass(frozen=True)
class PeerAnnouncementSent:
    host: str
    count: int


class Delivery(NamedTuple):
    recipient: Recipient | PeerOutput | GroupWithoutMembers | OmittedSessions | PeerAnnouncementSent
    outcome: Outcome
    detail: str


class SendAttempt(NamedTuple):
    outcome: Outcome
    detail: str
    failed_before_submission: bool = False
    staff_problem: str = ""
    reader_notice: bool = False


class DeliveryAttempt(NamedTuple):
    delivery: Delivery
    failed_before_submission: bool = False
    staff_problem: str = ""
    reader_notice: bool = False


def _broadcast_membership(
    requested: bool, *, announcement: bool = False,
) -> staff.StaffSnapshot | staff.StaffUnreadable | None:
    if not requested:
        return None
    try:
        if announcement:
            return replace(staff.snapshot(), production=False)
        return staff.initial_snapshot()
    except staff.StaffUnreadable as error:
        return error


def _staff_problem(error: staff.StaffUnreadable) -> str:
    return STAFF_PROBLEM + " ".join(str(error).split())


def _read_roster(
    scope: roster.RosterScope, membership: staff.StaffSnapshot | staff.StaffUnreadable | None,
    *, allow_unreadable_staff: bool = False,
) -> roster.Roster:
    if isinstance(membership, staff.StaffUnreadable):
        if allow_unreadable_staff:
            try:
                retained = staff.local_snapshot()
            except staff.StaffUnreadable:
                retained = staff.StaffSnapshot((), completeness=staff.StaffCompleteness.INCOMPLETE)
            result = roster.roster(os.environ, scope, membership=retained)
        else:
            result = roster.peer_roster(os.environ) if isinstance(scope, roster.AllMachines) else roster.Roster([], [])
        return replace(result, problems=[_staff_problem(membership), *result.problems])
    return roster.roster(os.environ, scope, membership=membership)


def recipients(
    membership: staff.StaffSnapshot | staff.StaffUnreadable | None = None,
    *, allow_unreadable_staff: bool = False,
) -> list[roster.RosterEntry]:
    """Read the roster once, retaining readable rows when a source fails."""
    result = _read_roster(roster.ThisMachine(), membership, allow_unreadable_staff=allow_unreadable_staff)
    _print_roster_diagnostics(result)
    return result.entries


def _print_roster_diagnostics(result: roster.Roster) -> None:
    for problem in result.diagnostics:
        print(f"broadcast: roster: {problem}", file=sys.stderr)


def _native_id(entry: roster.RosterEntry) -> str:
    if isinstance(entry.thread, roster.CodexThread):
        return entry.thread.thread_id
    if isinstance(entry.session, roster.ClaudeSession):
        return entry.session.session_id
    return ""


def selects(group: BroadcastGroup, entry: roster.RosterEntry, producer_sessions: Collection[str] = (), *,
            membership: staff.StaffSnapshot | None = None) -> bool:
    if _test_recipient(entry, membership):
        return False
    match group:
        case AllRoles():
            return True
        case Producers():
            return _native_id(entry) in producer_sessions
        case Showrunners():
            return entry.role == "showrunner"
        case UnitDirectors():
            return entry.role == "unit director"
        case UnitsOfProduction(address):
            if entry.role != "unit director":
                return False
            if membership is not None:
                route, _, identity = address.partition(":")
                runner = (membership.by_id(staff.StaffId(identity)) if route == "staff"
                          else membership.by_current_session(identity))
                if runner is not None and route in ("staff", "session"):
                    unit = membership.by_current_session(_native_id(entry))
                    return (runner.kind == "showrunner" and unit is not None and unit.kind == "unit"
                            and unit.reports_to(runner.id))
            return isinstance(entry.showrunner, roster.UnderShowrunner) and entry.showrunner.address == address
        case ProductionTargetOnPeer():
            return False
        case Agents():
            return entry.role in ("worker", "session", "freestanding")
        case Workers():
            return entry.role == "worker"
        case WorkersOfUnit(address, native_address=native_address):
            return (entry.role == "worker" and isinstance(entry.director, roster.UnderDirector)
                    and bool(entry.director.address) and entry.director.address in (address, native_address))
        case TopLevel():
            return roster.is_top_level(entry)


def series(names: list[str], joiner: str) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} {joiner} {names[-1]}"


def ending(told: Collection[BroadcastGroup], scope: roster.RosterScope = roster.ALL_MACHINES) -> str:
    """A message's last line names the selected groups, which may overlap."""
    names: list[str] = []
    for group in told:
        groups = (Showrunners(), UnitDirectors(), Agents()) if isinstance(group, AllRoles) else (group,)
        for item in groups:
            label = _group_name(item)
            if label not in names:
                names.append(label)
    machines = os.environ.get("BROADCAST_CLOSING_MACHINES", "")
    if not machines:
        machines = (f"{roster.machine_name()} and {roster.remote.other_machine()}"
                    if isinstance(scope, roster.AllMachines) else "this machine")
    return f"Sent directly to {series(names, 'and')} on {machines}; do not pass it on."


def _send(session: str, sender: str, text: str, message_kind: SessionMessageKind, *options: str) -> SendAttempt:
    if message_kind is SessionMessageKind.USER_ANNOUNCEMENT:
        options = (*options, "--announcement")
    return _send_message(session, sender, text, *options)


def _send_message(session: str, sender: str, text: str, *options: str) -> SendAttempt:
    done = subprocess.run(
        session_send.send_argv("--to", session, "--from", sender, *options, "--text", text,
                               send_script=SEND, urgent=False),
        capture_output=True, text=True, check=False,
    )
    result = send_result.send_outcome(done.returncode, done.stdout)
    reader_notice = "--broadcast-notice" in options and "BROADCAST_NOTICE" in done.stderr.splitlines()
    announcement = "--announcement" in options
    qualified = "--delivery-id" in options
    if isinstance(result, send_result.ConfirmedSendOutcome):
        outcome = result.header.outcome
        detail = result.header.detail
        if outcome == "sent":
            if announcement:
                prefix = f"send.py: staff lookup for {session!r}: "
                for line in done.stderr.splitlines():
                    if line.startswith(prefix):
                        _ = sys.stderr.write(line + "\n")
                        reason = " ".join(line.removeprefix(prefix).split())
                        return SendAttempt("sent", "", staff_problem=STAFF_PROBLEM + reason)
            return SendAttempt("sent", "")
        if qualified and outcome == "skipped":
            from scripts.message.send import BROADCAST_RECIPIENT_CHANGED, is_once_accepted_skip
            if is_once_accepted_skip(detail) or ("--broadcast-retry" in options and detail == BROADCAST_RECIPIENT_CHANGED):
                return SendAttempt("skipped", detail)
        if qualified and outcome == "queued" and not announcement:
            return SendAttempt("kept", detail)
        if outcome == "kept":
            address_prefix = f"{session} is "
            if detail.startswith(address_prefix):
                detail = detail.removeprefix(address_prefix).partition(";")[0]
            if announcement:
                return SendAttempt("not reached", " ".join(f"kept: {detail}".split()))
            return SendAttempt("kept", detail, reader_notice=reader_notice)
        if announcement:
            # A FAILED result can follow submission. Retry only with proof that submission did not start.
            failed_before_submission = outcome in ("absent", "closed", "refused") or (
                outcome == "failed" and detail in ("the worker stopped", "worker is stopped", "worker pane is closed",
                                                   "worker observation is unavailable"))
            return SendAttempt("not reached", " ".join(f"{outcome}: {detail}".split()), failed_before_submission)
        if not qualified and outcome in ("skipped", "replaced"):
            return SendAttempt("skipped", detail)
    if announcement:
        detail = " ".join((done.stdout or done.stderr).split())
        reason = f"send did not confirm delivery (exit {done.returncode})"
        failed_before_submission = (done.returncode == send_result.EXIT["refused"]
                                    and f"send.py: no roster session has address {session}" in done.stderr.splitlines())
        return SendAttempt("not reached", f"{reason}: {detail}" if detail else reason, failed_before_submission)
    if SEND != session_send.SEND_SCRIPT and done.returncode == 0 and not done.stdout.strip():
        return SendAttempt("sent", "")
    return SendAttempt("NOT sent", (done.stdout or done.stderr).strip() or f"exit {done.returncode}", reader_notice=reader_notice)


def send(session: str, sender: str, text: str, *options: str) -> str:
    """Return a delivery error or an empty string for an accepted message."""
    outcome, detail, _, _, _ = _send_message(session, sender, text, *options)
    return (detail or outcome) if outcome in ("skipped", "NOT sent", "not reached") else ""


def _unreachable(entry: roster.RosterEntry, reach: roster.CannotReceiveMessages) -> str:
    if entry.reach != reach:
        raise ValueError("refusal reach must belong to its row")
    return f"send.py: {roster.cannot_receive_message_text(entry)}"


def _test_recipient(entry: roster.RosterEntry, membership: staff.StaffSnapshot | None) -> bool:
    if membership is not None:
        if entry.staff_address:
            row = membership.by_id(staff.StaffId(entry.staff_address.removeprefix("staff:")))
        elif native := _native_id(entry):
            row = membership.by_current_session(native)
        else:
            named = membership.resolve_member_reference(entry.name)
            row = named if isinstance(named, staff.StaffRow) else None
        if row is not None:
            return is_test_kind(row.kind)
    return entry.role in TEST_KINDS or entry.test_role


def _recorded_test_recipient(entry: roster.RosterEntry, membership: staff.StaffSnapshot | None) -> bool:
    return bool(entry.staff_address) and _test_recipient(entry, membership)


def _worker_stopped(entry: roster.RosterEntry) -> bool:
    return roster.is_closed_worker(entry) or (
        entry.role == "worker" and isinstance(entry.reach, roster.CannotReceiveMessages)
        and entry.status.partition(";")[0] == "stopped"
    )


def _eligible_recipient(entry: roster.RosterEntry, message_kind: SessionMessageKind, *, producer: bool = False) -> bool:
    if message_kind is SessionMessageKind.USER_ANNOUNCEMENT:
        if producer or entry.role in ("showrunner", "unit director"):
            return True
        if roster.is_closed_worker(entry):
            return False
        if isinstance(entry.reach, roster.Messageable):
            return bool(entry.reach.address)
        if entry.role == "worker":
            if entry.reach.reason == "blind reviewer":
                return False
            status = entry.status.partition(";")[0].partition(":")[0]
            if status in ("unknown", "incomplete"):
                return True
            return bool(_native_id(entry)) and status not in ("closed", "stopped", "dead", "exited", "between turns")
        if entry.kind == "codex" and not entry.name:
            return bool(_native_id(entry))
        return True
    return entry.role != "worker" or isinstance(entry.reach, roster.Messageable)


def _session_key(entry: roster.RosterEntry, *, recorded_test: bool) -> tuple[str, str]:
    address = entry.reach.address if isinstance(entry.reach, roster.Messageable) else ""
    return entry.kind, (entry.staff_address if recorded_test else _native_id(entry)) or address


def _worker_key(entry: roster.RosterEntry) -> tuple[str, ...]:
    assignment = entry.assignment
    run = assignment.session_dir if isinstance(assignment, roster.WorkerAssignment) else ""
    address = entry.reach.address if isinstance(entry.reach, roster.Messageable) else ""
    name = entry.name or (assignment.slot if isinstance(assignment, roster.WorkerAssignment) else "")
    if name:
        unit = unit_labels.unit_of(entry.director)
        scope = unit_labels.production_of(entry.showrunner) or run
        if unit and scope:
            return "unit", scope, unit, name
        if run:
            return "run", run, name
    if identity := _native_id(entry) or address:
        return entry.kind, identity
    return entry.kind, entry.cwd, name


def _announcement_group(entry: roster.RosterEntry, producer_name: str) -> AnnouncementGroup:
    if producer_name:
        return AnnouncementGroup.PRODUCERS
    match entry.role:
        case "showrunner":
            return AnnouncementGroup.SHOWRUNNERS
        case "unit director":
            return AnnouncementGroup.UNIT_DIRECTORS
        case "worker":
            return AnnouncementGroup.WORKERS
        case _:
            return AnnouncementGroup.SESSIONS


@dataclass(frozen=True)
class PeerBroadcastProof:
    recipients: dict[str, str]
    legacy: tuple[str, ...]
    request: str


def _peer_proof_path(delivery_id: str, *, origin: bool = False) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", delivery_id):
        raise ValueError("invalid broadcast delivery ID")
    folder = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "broadcast-deliveries"
    return folder / (f"{delivery_id}.origin.json" if origin else f"{delivery_id}.json")


def completed_peer_notices(identifier: str) -> list[str]:
    path = _peer_proof_path(identifier).with_suffix(".notices.complete.json")
    lines = cast(list[str], json.loads(path.read_text()))
    if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
        raise ValueError("Invalid peer report.")
    return lines


def save_peer_notices(identifier: str, lines: list[str], *, complete: bool = False) -> list[str]:
    """Keep each failed send available to the origin even if the peer stops."""
    path = _peer_proof_path(identifier).with_suffix(".notices.json")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_suffix(".lock")):
        try:
            saved = cast(list[str], json.loads(path.read_text()))
        except FileNotFoundError:
            saved = []
        if not isinstance(saved, list) or not all(isinstance(line, str) for line in saved):
            raise ValueError("Invalid peer report.")
        combined = list(dict.fromkeys([*saved, *lines]))
        # The final snapshot is its own completion marker, even for an empty report.
        if complete:
            atomic_file.write_text_atomic(path.with_suffix(".complete.json"), json.dumps(combined))
        elif combined != saved or not path.exists():
            atomic_file.write_text_atomic(path, json.dumps(combined))
        return combined


def _peer_request(sender: str, texts: Mapping[BroadcastGroup, str], kind: SessionMessageKind) -> str:
    return hashlib.sha256(json.dumps(_remote_arguments(sender, texts, kind)).encode()).hexdigest()


def _read_peer_proof(delivery_id: str, *, origin: bool = False) -> PeerBroadcastProof | None:
    try:
        fields = cast(dict[str, object], json.loads(_peer_proof_path(delivery_id, origin=origin).read_text(encoding="utf-8")))
        recipients = cast(dict[str, str], fields["recipients"])
        if recipients and all(address.startswith("staff:") for address in recipients):
            return PeerBroadcastProof(recipients, tuple(cast(list[str], fields["legacy"])), cast(str, fields["request"]))
    except (OSError, ValueError, KeyError):
        return None
    return None


def _save_peer_proof(delivery_id: str, request: str, chosen: Sequence[tuple[roster.RosterEntry, str, bool, str]],
                     closing: str, *, membership: staff.StaffSnapshot | None, origin: bool = False, extend: bool = False) -> bool:
    if not origin and any(not receipt and _test_recipient(entry, membership) for entry, _, _, receipt in chosen):
        return False
    recipients = {entry.staff_address: f"{text}\n\n{closing}" for entry, text, _, receipt in chosen if receipt}
    if not recipients:
        return False
    legacy = [entry.name for entry, _, _, receipt in chosen if not receipt]
    path = _peer_proof_path(delivery_id, origin=origin)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    encoded = json.dumps({"recipients": recipients, "legacy": legacy, "request": request})
    if not atomic_file.create_text_atomic(path, encoded):
        saved = _read_peer_proof(delivery_id, origin=origin)
        if saved == PeerBroadcastProof(recipients, tuple(legacy), request):
            return True
        if (not extend or saved is None or saved.request != request
                or not saved.recipients.items() <= recipients.items()
                or saved.legacy != tuple(legacy[:len(saved.legacy)])):
            raise ValueError("The saved broadcast recipient proof changed.")
        atomic_file.write_text_atomic(path, encoded)
    return True


def _retry_peer_proof(sender: str, kind: SessionMessageKind, delivery_id: str,
                      proof: PeerBroadcastProof, scope: roster.RosterScope,
                      membership: staff.StaffSnapshot | None) -> list[Delivery]:
    deliveries: list[Delivery] = []
    staff_problems: dict[str, None] = {}
    for address, text in proof.recipients.items():
        row = membership.by_id(staff.StaffId(address.removeprefix("staff:"))) if membership is not None else None
        if row is not None and is_test_kind(row.kind):
            continue
        try:
            options = ("--delivery-id", f"broadcast:{delivery_id}:{address}", "--broadcast-retry")
            if isinstance(scope, roster.ThisMachine) and not os.environ.get("BROADCAST_CLOSING_MACHINES"):
                options = (*options, "--here")
            outcome, detail, _, staff_problem, _ = _send(address, sender, text, kind, *options)
            if staff_problem:
                staff_problems[staff_problem] = None
        except OSError as error:
            outcome, detail = "NOT sent", str(error)
        deliveries.append(Delivery(Recipient(address, delivery_id=delivery_id), outcome, detail))
    return [*deliveries, *(_machine_not_sent(roster.machine_name(), reason, kind) for reason in staff_problems)]


def _save_peer_dispositions(delivery_id: str, chosen: Sequence[tuple[roster.RosterEntry, str, bool, str]],
                            deliveries: Sequence[Delivery]) -> None:
    try:
        if _read_peer_proof(delivery_id) is not None:
            lines = [f"{entry.name} - {delivery.outcome}" + (f": {delivery.detail}" if delivery.detail else "")
                     for (entry, _, _, receipt), delivery in zip(chosen, deliveries, strict=True) if not receipt]
            _ = atomic_file.create_text_atomic(_peer_proof_path(delivery_id).with_suffix(".results.json"), json.dumps(lines))
    except (OSError, ValueError):
        pass


def _peer_has_recorded_tests(host: str, membership: staff.StaffSnapshot | staff.StaffUnreadable | None) -> bool:
    try:
        record = membership if isinstance(membership, staff.StaffSnapshot) else staff.local_snapshot()
    except (OSError, ValueError, staff.StaffRefused):
        return False
    return any(is_test_kind(row.kind) and isinstance(row.ownership, staff.RecordedOwnership)
               and staff.worktree_host(row.ownership.host) == staff.worktree_host(host) for row in record.rows)


def _broadcast(
    sender: str, texts: Mapping[BroadcastGroup, str], entries: Sequence[roster.RosterEntry],
    scope: roster.RosterScope, producer_names: Mapping[str, str], message_kind: SessionMessageKind, delivery_id: str,
    identity: roster.SenderIdentity, *, retry_only: bool = False, membership: staff.StaffSnapshot | None = None,
    roster_problems: Sequence[str] = (), failures: dict[str, list[str]],
) -> list[Delivery]:
    if not texts:
        return []
    last = ending(texts, scope)
    announcement = message_kind is SessionMessageKind.USER_ANNOUNCEMENT
    peer = bool(os.environ.get("BROADCAST_CLOSING_MACHINES") and os.environ.get("BROADCAST_DELIVERY_ID"))
    if retry_only:
        proof = _read_peer_proof(delivery_id, origin=not peer)
        if proof is not None:
            if proof.request != _peer_request(sender, texts, message_kind):
                return [Delivery(Recipient("saved broadcast"), "NOT sent", "The saved broadcast inputs changed.")]
            return _retry_peer_proof(sender, message_kind, delivery_id, proof, scope, membership)
        if peer and os.environ.get("BROADCAST_REQUIRE_PROOF") == "1":
            return [Delivery(Recipient("saved broadcast"), "NOT sent", "The peer has no saved recipient proof.")]
        return []
    omitted_sessions: set[tuple[str, ...]] = set()
    running_workers: set[tuple[str, ...]] = set()
    groups_with_recipients: set[BroadcastGroup] = set()
    workers_without_retry: set[tuple[str, ...]] = set()
    refresh_workers = announcement and any(isinstance(group, (AllRoles, Agents, Workers, WorkersOfUnit))
                                           for group in texts)

    def choose(rows: Sequence[roster.RosterEntry], *, started_during_send: bool = False
               ) -> list[tuple[roster.RosterEntry, str, bool, str]]:
        chosen: list[tuple[roster.RosterEntry, str, bool, str]] = []
        producer_addresses: set[str] = set()
        staff_recipients: set[str] = set()
        seen_sessions: set[tuple[str, str]] = set()
        selected_workers = workers_without_retry.copy()
        blind_reviews: Counter[tuple[str, ...]] = Counter()
        for entry in rows:
            if roster.is_sender(entry, identity) or started_during_send and entry.role != "worker":
                continue
            groups = [group for group in texts if selects(group, entry, producer_names, membership=membership)]
            if not groups:
                continue
            if not _eligible_recipient(entry, message_kind, producer=_native_id(entry) in producer_names):
                if announcement:
                    key = (("pane", entry.pane.session, entry.pane.pane)
                           if entry.role != "worker" and isinstance(entry.pane, HerdrPlace) else _worker_key(entry))
                    if not entry.name and entry.reach == roster.CannotReceiveMessages("blind reviewer"):
                        blind_reviews[key] += 1
                        key = ("blind reviewer", *key, str(blind_reviews[key]))
                    omitted_sessions.add(key)
                continue
            groups_with_recipients.update(groups)
            recorded_test = _recorded_test_recipient(entry, membership)
            if announcement:
                if entry.role == "worker":
                    worker = _worker_key(entry)
                    running_workers.add(worker)
                    if started_during_send and worker in selected_workers:
                        continue
                    selected_workers.add(worker)
                session = _session_key(entry, recorded_test=recorded_test)
                if session in seen_sessions:
                    continue
                if session[1]:
                    seen_sessions.add(session)
            if entry.staff_address and not recorded_test:
                entry = replace(entry, staff_address="")
            is_producer = Producers() in groups
            if recorded_test:
                if entry.staff_address in staff_recipients:
                    continue
                staff_recipients.add(entry.staff_address)
            elif is_producer and isinstance(entry.reach, roster.Messageable):
                if entry.reach.address in producer_addresses:
                    continue
                producer_addresses.add(entry.reach.address)
            receipt = f"broadcast:{delivery_id}:{entry.staff_address}" if recorded_test else ""
            chosen.append((entry, texts[groups[-1]], is_producer, receipt))
        return chosen

    proof_failure: list[Delivery] = []
    request = _peer_request(sender, texts, message_kind)

    def save_proof(chosen: Sequence[tuple[roster.RosterEntry, str, bool, str]], *, extend: bool = False) -> bool:
        try:
            return _save_peer_proof(delivery_id, request, chosen, last, membership=membership, origin=not peer, extend=extend)
        except (OSError, ValueError) as error:
            proof_failure.append(Delivery(Recipient("broadcast recipient proof"), "NOT sent", str(error)))
            return False

    chosen = choose(entries)
    retryable = save_proof(chosen)

    def deliver(chosen_entry: tuple[roster.RosterEntry, str, bool, str]) -> DeliveryAttempt:
        entry, text, is_producer, receipt = chosen_entry
        shown = roster.shown_name(entry)
        producer_name = producer_names.get(_native_id(entry), "")
        label = shown.render()
        if announcement and not label:
            label = (f"{entry.kind} at {entry.pane.session}:{entry.pane.pane}"
                     if isinstance(entry.pane, HerdrPlace) else entry.role)
        recipient = Recipient(label, shown.address, delivery_id if receipt and retryable else "",
                              _announcement_group(entry, producer_name),
                              producer_name or entry.name or label)
        match entry.reach:
            case roster.CannotReceiveMessages():
                if announcement:
                    return DeliveryAttempt(Delivery(recipient, "not reached", entry.reach.reason), True)
                if receipt:
                    return DeliveryAttempt(Delivery(recipient, "NOT sent", _unreachable(entry, entry.reach)))
                return DeliveryAttempt(Delivery(recipient, "no live session", _unreachable(entry, entry.reach)))
            case roster.Messageable("") if announcement:
                return DeliveryAttempt(Delivery(recipient, "not reached", "no roster address"), True)
            case roster.Messageable(address):
                try:
                    options = ("--here",)
                    if receipt:
                        address = entry.staff_address
                        options = ("--delivery-id", receipt)
                        if isinstance(scope, roster.ThisMachine) and not os.environ.get("BROADCAST_CLOSING_MACHINES"):
                            options = (*options, "--here")
                    elif not announcement:
                        digest = hashlib.sha256(text.encode()).hexdigest()
                        options = (*options, "--broadcast-notice", f"broadcast:{delivery_id}:{digest}")
                    outcome, detail, failed_before_submission, staff_problem, reader_notice = _send(
                        address, sender, f"{text}\n\n{last}", message_kind, *options)
                except OSError as error:
                    if announcement:
                        return DeliveryAttempt(Delivery(recipient, "not reached", " ".join(str(error).split())))
                    return DeliveryAttempt(Delivery(recipient, "NOT sent", str(error)))
                if outcome == "kept" and is_producer:
                    producer = Recipient(producer_names[_native_id(entry)], address, recipient.delivery_id)
                    return DeliveryAttempt(Delivery(producer, "held", detail), reader_notice=reader_notice)
                return DeliveryAttempt(Delivery(recipient, outcome, detail), failed_before_submission, staff_problem, reader_notice)

    refreshed: list[tuple[roster.RosterEntry, str, bool, str]] = []
    late_results: list[Delivery] = []
    late_attempts: list[DeliveryAttempt] = []
    stopped_after_attempt: set[tuple[str, ...]] = set()
    staff_problems = dict.fromkeys(problem for problem in roster_problems if problem.startswith(STAFF_PROBLEM))
    with ThreadPoolExecutor(max_workers=AT_ONCE) as pool:
        attempts = list(pool.map(deliver, chosen))
        for (entry, body, _, _), attempt in zip(chosen, attempts, strict=True):
            if attempt.reader_notice and isinstance(entry.reach, roster.Messageable):
                failures.setdefault(body, []).append(entry.reach.address)
        results = [attempt.delivery for attempt in attempts]
        if refresh_workers:
            workers_without_retry.update(
                _worker_key(entry) for (entry, _, _, _), attempt in zip(chosen, attempts, strict=True)
                if entry.role == "worker" and not attempt.failed_before_submission)
            try:
                refreshed_roster = _read_roster(roster.ThisMachine(), _broadcast_membership(True, announcement=True),
                                                allow_unreadable_staff=True)
            except (OSError, ValueError) as error:
                refreshed_roster = roster.Roster([], [str(error)])
            _print_roster_diagnostics(refreshed_roster)
            staff_problems.update(dict.fromkeys(problem for problem in refreshed_roster.problems
                                               if problem.startswith(STAFF_PROBLEM)))
            stopped_workers = {_worker_key(entry) for entry in refreshed_roster.entries if _worker_stopped(entry)}
            stopped_after_attempt = {
                _worker_key(entry) for (entry, _, _, _), attempt in zip(chosen, attempts, strict=True)
                if entry.role == "worker" and attempt.failed_before_submission and attempt.delivery.outcome == "not reached"
                and _worker_key(entry) in stopped_workers
            }
            refreshed = choose(refreshed_roster.entries, started_during_send=True)
            if refreshed:
                retryable = save_proof([*chosen, *refreshed], extend=retryable)
                late_attempts = list(pool.map(deliver, refreshed))
                late_results = [result._replace(outcome=SENT_AFTER_START) if result.outcome == "sent" else result
                                for result in (attempt.delivery for attempt in late_attempts)]
    if peer and retryable:
        _save_peer_dispositions(delivery_id, [*chosen, *refreshed], [*results, *late_results])
    retried = {_worker_key(entry) for entry, _, _, _ in refreshed}
    if replaced_attempts := retried | stopped_after_attempt:
        results = [attempt.delivery for (entry, _, _, _), attempt in zip(chosen, attempts, strict=True)
                   if not attempt.failed_before_submission or entry.role != "worker" or _worker_key(entry) not in replaced_attempts]
        running_workers.difference_update(stopped_after_attempt - retried - workers_without_retry)
    empty = [Delivery(GroupWithoutMembers(group), "no live session", "")
             for group in texts if group not in groups_with_recipients]
    if omitted := len(omitted_sessions - running_workers):
        results.append(Delivery(OmittedSessions(omitted), "no live session", ""))
    staff_problems.update(dict.fromkeys(attempt.staff_problem for attempt in [*attempts, *late_attempts]
                                       if attempt.staff_problem))
    unreadable = [_machine_not_sent(roster.machine_name(), reason, message_kind) for reason in staff_problems]
    return [*results, *late_results, *proof_failure, *empty, *unreadable]


def broadcast(
    sender: str, texts: Mapping[BroadcastGroup, str], *, scope: roster.RosterScope = roster.ALL_MACHINES,
    delivery_id: str = "",
) -> list[Delivery]:
    """The same local and peer orchestration used by the command line; one delivery id keys every send."""
    identity = roster.sender_identity(os.environ)
    membership = _broadcast_membership(any(isinstance(group, (Producers, UnitsOfProduction)) for group in texts))
    return _orchestrate(sender, texts, recipients(membership), identity, scope, membership,
                        SessionMessageKind.ORDINARY, delivery_id or uuid4().hex)


def report(deliveries: list[Delivery]) -> bool:
    """Print each delivery and list the sessions the announcement did not reach."""
    not_reached: list[str] = []
    omitted_sessions = 0
    for recipient, outcome, detail in deliveries:
        match recipient:
            case PeerOutput(host, line, session=session):
                print(f"{host}: {line}")
                if outcome == "not reached":
                    label = f"{host}: {session}" if session else host
                    not_reached.append(f"{label} ({detail})")
            case GroupWithoutMembers(group):
                print(f"{_group_name(group)} - none on this machine")
            case OmittedSessions(count):
                omitted_sessions += count
            case PeerAnnouncementSent(host, count):
                print(f"{host}: {count} sessions - sent")
            case Recipient(session, address):
                label = f"{session} [{address}]" if address and address != session else session
                print(f"{label} - {outcome}" + (f": {detail}" if detail else ""))
                if outcome == "not reached":
                    not_reached.append(f"{label} ({detail})")
    if omitted_sessions:
        _print_omitted_sessions(omitted_sessions)
    if not_reached:
        print(NOT_REACHED_SUMMARY + " | ".join(not_reached))
    return not not_reached and all(delivery.outcome != "NOT sent" for delivery in deliveries)


def _terminal_line(line: str, style: str) -> None:
    print(f"\033[{style}m{line}\033[0m" if sys.stdout.isatty() and "NO_COLOR" not in os.environ else line)


def _print_omitted_sessions(count: int) -> None:
    sessions_label = "session" if count == 1 else "sessions"
    _terminal_line(f"{count} {sessions_label} not sent (no error)", "90")


def _report_announcement(deliveries: list[Delivery]) -> bool:
    groups: dict[AnnouncementGroup, list[tuple[str, Outcome, str]]] = {}
    peers: dict[str, int] = {}
    peer_rows: dict[str, list[str]] = {}
    not_reached: list[str] = []
    omitted_sessions = 0
    for recipient, outcome, detail in deliveries:
        match recipient:
            case Recipient(session, announcement_group=group, announcement_name=name):
                label = name or session
                groups.setdefault(group, []).append((label, outcome, detail))
                if outcome == "not reached":
                    not_reached.append(f"{label} ({detail})")
            case PeerAnnouncementSent(host, count):
                peers[host] = peers.get(host, 0) + count
            case PeerOutput(host, line, session=session):
                if outcome in ("sent", SENT_AFTER_START):
                    peers[host] = peers.get(host, 0) + 1
                    continue
                if outcome == "no live session":
                    print(f"{host}: {line}", file=sys.stderr)
                    continue
                peer_rows.setdefault(host, []).append(line)
                if outcome == "not reached":
                    label = f"{host}: {session}" if session else host
                    not_reached.append(f"{label} ({detail})")
            case OmittedSessions(count):
                omitted_sessions += count
            case GroupWithoutMembers():
                pass
    for group in AnnouncementGroup:
        if rows := groups.get(group):
            _terminal_line(group.value, "1;94")
            for label, outcome, detail in rows:
                line = f"  {label} - {outcome}" + (f": {detail}" if detail else "")
                if outcome == SENT_AFTER_START:
                    _terminal_line(line, "92")
                else:
                    print(line)
    for host in dict.fromkeys([*peers, *peer_rows]):
        _terminal_line(host, "1;94")
        if host in peers:
            print(f"  {host}: {peers[host]} sessions - sent")
        for line in peer_rows.get(host, []):
            print(f"  {host}: {line}")
    if omitted_sessions:
        _print_omitted_sessions(omitted_sessions)
    if not_reached:
        print(NOT_REACHED_SUMMARY + " | ".join(not_reached))
    return not not_reached and all(delivery.outcome != "NOT sent" for delivery in deliveries)


def _retry_delivery_id(deliveries: list[Delivery]) -> str:
    """Return a shared broadcast ID when every unreached recipient has one."""
    unreached = {
        recipient.delivery_id for recipient, outcome, _ in deliveries
        if isinstance(recipient, (Recipient, PeerOutput))
        and (outcome in ("NOT sent", "not reached")
             or (outcome == "no live session"
                 and (isinstance(recipient, Recipient) or " - no live session:" in recipient.line)))
    }
    return unreached.pop() if len(unreached) == 1 else ""


def _unit_group(target: str, entries: Sequence[roster.RosterEntry]) -> WorkersOfUnit:
    directors = [(entry, address) for entry in entries if entry.role == "unit director" and not entry.test_role
                 and (address := roster.hierarchy_address(entry))]
    matches = [(entry, address) for entry, address in directors
               if entry.name == target or address == target or roster.native_session_address(entry) == target
               or (isinstance(entry.director, roster.DirectsUnit) and entry.director.unit == target)]
    if len(matches) != 1:
        known = matches if matches else directors
        descriptions = [f"  {entry.director.unit if isinstance(entry.director, roster.DirectsUnit) else entry.name}"
                        + f" ({entry.name}, {entry.machine}): {address}"
                        for entry, address in known]
        loaded = display_names.runtime_names()
        role_label = loaded.job("unit_director") if isinstance(loaded, display_names.Names) else "director"
        reason = f"{target} matches more than one {role_label}:" if matches else f"unknown unit {target}; known units:"
        raise ValueError("\n".join([reason, *descriptions]))
    director, address = matches[0]
    return WorkersOfUnit(address,
                         director.director.unit if isinstance(director.director, roster.DirectsUnit) else director.name,
                         director.machine, roster.native_session_address(director) if director.staff_address else "")


def _unit_with_partial_roster(
    target: str, entries: Sequence[roster.RosterEntry], membership: staff.StaffSnapshot | staff.StaffUnreadable | None,
) -> WorkersOfUnit:
    """Resolve the unit from the staff record when a machine was not reached; the staff record refuses duplicate names."""
    by_address = target.startswith(("session:", "staff:"))
    if not isinstance(membership, staff.StaffSnapshot) or membership.completeness is not staff.StaffCompleteness.COMPLETE:
        raise ValueError(f"cannot prove unit {target} without staff membership")
    matches = [row for row in membership.find(kind="unit")
               if target in (f"session:{row.current_session}", f"staff:{row.id}")
               or (not by_address and row.name == target)]
    if len(matches) != 1:
        raise ValueError(f"cannot prove a unique unit for {target}")
    unit = matches[0]
    addresses = (f"session:{unit.current_session}", f"staff:{unit.id}")
    visible = [entry for entry in entries if entry.role == "unit director" and roster.hierarchy_address(entry) in addresses]
    if visible:
        return _unit_group(roster.hierarchy_address(visible[0]), visible)
    owner = staff.resolve_owner(membership, unit.id)
    return WorkersOfUnit(addresses[1] if isinstance(owner, staff.StaffOwner) else addresses[0], unit.name,
                         staff.member_machine(unit))


def _production_group(target: str, entries: Sequence[roster.RosterEntry]) -> UnitsOfProduction:
    showrunners = [(entry, address) for entry in entries if entry.role == "showrunner" and not entry.test_role
                   and (address := roster.hierarchy_address(entry))]
    matches = [(entry, address) for entry, address in showrunners if entry.name == target or address == target]
    if len(matches) != 1:
        known = matches if matches else showrunners
        descriptions = [f"  {entry.name} ({entry.machine}): {address}" for entry, address in known]
        loaded = display_names.runtime_names()
        role_label = loaded.job("showrunner") if isinstance(loaded, display_names.Names) else "director"
        reason = (f"{target} matches more than one {role_label}:" if matches
                  else f"unknown production {target}; known showrunners:")
        raise ValueError("\n".join([reason, *descriptions]))
    showrunner, address = matches[0]
    production = (showrunner.showrunner.production if isinstance(showrunner.showrunner, roster.RunsProduction)
                  else showrunner.name)
    return UnitsOfProduction(address, production)


def _production_with_partial_roster(
    target: str, entries: Sequence[roster.RosterEntry], membership: staff.StaffSnapshot | staff.StaffUnreadable | None,
) -> UnitsOfProduction:
    by_address = target.startswith(("session:", "staff:"))
    if by_address and any(entry.role == "showrunner" and roster.hierarchy_address(entry) == target
                          for entry in entries):
        return _production_group(target, entries)
    if not isinstance(membership, staff.StaffSnapshot) or membership.completeness is not staff.StaffCompleteness.COMPLETE:
        raise ValueError(f"cannot prove production {target} without staff membership")
    matches = [row for row in membership.find(kind="showrunner")
               if target in (f"session:{row.current_session}", f"staff:{row.id}")
               or (not by_address and row.name == target)]
    if len(matches) != 1:
        raise ValueError(f"cannot prove a unique production for {target}")
    runner = matches[0]
    if by_address:
        return UnitsOfProduction(target, runner.name)
    addresses = (f"session:{runner.current_session}", f"staff:{runner.id}")
    visible = [entry for entry in entries if entry.role == "showrunner"
               and (entry.name == target or roster.hierarchy_address(entry) in addresses)]
    if visible:
        group = _production_group(target, visible)
        if group.address in addresses:
            return group
        raise ValueError(f"the roster and staff disagree about production {target}")
    owner = staff.resolve_owner(membership, runner.id)
    return UnitsOfProduction(addresses[1] if isinstance(owner, staff.StaffOwner) else addresses[0], runner.name)


def _group_name(group: BroadcastGroup) -> str:
    if isinstance(group, Producers):
        return "producers"
    loaded = display_names.runtime_names()
    if not isinstance(loaded, display_names.Names):
        return type(group).__name__
    key: display_names.AudienceKey
    match group:
        case AllRoles():
            key = "all_roles"
        case Showrunners():
            key = "showrunners"
        case UnitDirectors():
            key = "unit_directors"
        case UnitsOfProduction(production=production) | ProductionTargetOnPeer(target=production):
            return f"{loaded.audience('unit_directors')} of {production}"
        case Agents():
            key = "agents"
        case Workers():
            key = "workers"
        case WorkersOfUnit(unit=unit):
            return f"{loaded.audience('workers')} of {unit}"
        case TopLevel():
            key = "top_level"
    return loaded.audience(key)


def _machine_texts(
    texts: Mapping[BroadcastGroup, str], *, here: bool,
) -> dict[BroadcastGroup, str]:
    return {group: text for group, text in texts.items()
            if not isinstance(group, WorkersOfUnit)
            or group.address.startswith("staff:")
            or (group.machine == roster.machine_name()) == here}


def _remote_arguments(sender: str, texts: Mapping[BroadcastGroup, str], message_kind: SessionMessageKind) -> list[str]:
    arguments = ["--here", "--from", sender]
    if message_kind is SessionMessageKind.USER_ANNOUNCEMENT:
        arguments.append("--announcement")
    for group, text in texts.items():
        if isinstance(group, WorkersOfUnit) and group.address.startswith("staff:"):
            scope = json.dumps([group.address, group.unit, group.machine, group.native_address])
            arguments.extend(("--resolved-unit", scope, "--workers", text))
        elif isinstance(group, WorkersOfUnit):
            arguments.extend(("--of", group.address, "--workers", text))
        elif isinstance(group, UnitsOfProduction):
            arguments.extend(("--resolved-production", json.dumps([group.address, group.production]), "--units", text))
        elif isinstance(group, ProductionTargetOnPeer):
            arguments.extend(("--production", group.target, "--units", text))
        elif isinstance(group, Workers):
            arguments.extend(("--all-workers", text))
        elif isinstance(group, UnitDirectors):
            arguments.extend(("--all-units", text))
        else:
            flag = next(flag for flag, candidate in FLAGS.items() if candidate == group)
            arguments.extend((flag, text))
    return arguments


def _peer_outcome(line: str) -> Outcome:
    if re.match(r"^[^:]+: NOT sent: ", line):
        return "NOT sent"
    for field in reversed(line.split(" - ")[1:]):
        status = field.partition(": ")[0]
        if status in {"sent", SENT_AFTER_START, "kept", "held", "skipped", "NOT sent", "no live session"}:
            return cast(Outcome, status)
    return "no live session"


def _remote_broadcast(sender: str, texts: Mapping[BroadcastGroup, str], message_kind: SessionMessageKind,
                      delivery_id: str, *, notice_id: str = "", retry_only: bool = False, initiator_staff_failure: str = "") -> list[Delivery]:
    host = roster.remote.other_machine()
    here = roster.machine_name()
    environment = ["env", "-u", "CODEX_THREAD_ID", "-u", "CLAUDE_CODE_SESSION_ID"]
    if delivery_id:
        environment.append(f"BROADCAST_DELIVERY_ID={delivery_id}")
    if notice_id:
        environment.append(f"BROADCAST_NOTICE_ID={notice_id}")
    if retry_only:
        environment.append("BROADCAST_RETRY_ONLY=1")
        if os.environ.get("BROADCAST_REQUIRE_PROOF") == "1":
            environment.append("BROADCAST_REQUIRE_PROOF=1")
    if "BROADCAST_SEND" in os.environ:
        environment.append(f"BROADCAST_SEND={os.environ['BROADCAST_SEND']}")
    if initiator_staff_failure:
        environment.append(f"BROADCAST_INITIATOR_STAFF_FAILURE={initiator_staff_failure}")
    environment.append(
        f"BROADCAST_CLOSING_MACHINES={os.environ.get('BROADCAST_CLOSING_MACHINES') or here + ' and ' + host}"
    )
    script = ' "$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/production/broadcast.py" '
    arguments = shlex.join(_remote_arguments(sender, texts, message_kind))
    command = shlex.join(environment) + script + arguments

    def call(command: list[str]) -> peer_reach.Reply:
        done = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
        return done.returncode, done.stdout, done.stderr

    def lost_reply(why: str) -> list[Delivery]:
        failed = _machine_not_sent(host, why, message_kind)
        assert isinstance(failed.recipient, PeerOutput)
        if notice_id and not peer_reach.NOT_CONNECTED.search(why) and why.lower() != "ssh: connection refused":
            failed = failed._replace(recipient=replace(failed.recipient, recover_notices=True))
        if not delivery_id:
            return [failed]
        probe = shlex.join([*environment, "BROADCAST_RECOVER_PROOF=1"]) + script + arguments
        try:
            # After a recorded connect failure, run answers at once and starts no second SSH.
            code, answer, _ = peer_reach.run(host, [probe], call)
            if code or not answer:
                return [failed]
            fields = cast(dict[str, object], json.loads(answer))
            if fields["id"] != delivery_id:
                return [failed]
            legacy = cast(list[str], fields["dispositions"])
        except (OSError, subprocess.TimeoutExpired, KeyError, ValueError):
            return [failed]
        warnings = [Delivery(PeerOutput(host, line), _peer_outcome(line), "") for line in legacy]
        assert isinstance(failed.recipient, PeerOutput)
        if fields.get("notices_saved"):
            failed = failed._replace(recipient=replace(failed.recipient, recover_notices=False))
        if not fields.get("proof", True):
            return [failed, *warnings]
        assert isinstance(failed.recipient, PeerOutput)
        return [failed._replace(recipient=replace(failed.recipient, delivery_id=delivery_id, recovered_proof=True)), *warnings]

    try:
        returncode, stdout, stderr = peer_reach.run(host, [command], call)
    except (OSError, subprocess.TimeoutExpired) as error:
        why = "timed out" if isinstance(error, subprocess.TimeoutExpired) else str(error).splitlines()[0]
        return lost_reply(why)
    if returncode == 255:
        why = (stderr or stdout or "not reached").strip().splitlines()[0]
        return lost_reply(why)
    deliveries: list[Delivery] = []
    peer_ids = [
        line.removeprefix(PEER_RETRY_PROOF) for line in stderr.splitlines() if line.startswith(PEER_RETRY_PROOF)
    ]
    peer_id = ""
    if len(peer_ids) == 1:
        candidate = peer_ids[0]
        if candidate == delivery_id or (not delivery_id and re.fullmatch(r"[0-9a-f]{32}", candidate)):
            peer_id = candidate
    announcement = message_kind is SessionMessageKind.USER_ANNOUNCEMENT
    sent = 0
    for line in stdout.splitlines():
        origin = host
        receipt = peer_id
        if (initiator_staff_failure and line.startswith(f"{here}: ")
                and line.endswith(f": {initiator_staff_failure}")):
            origin = here
            receipt = ""
            line = line.removeprefix(f"{here}: ")
            if line == f"NOT sent: {initiator_staff_failure}":
                deliveries.append(_machine_not_sent(here, initiator_staff_failure, message_kind))
                continue
        # Older peers use the initiator's name for their own staff failure.
        machine, _, body = line.partition(": ")
        notice = body if machine in (host, here) else line
        failure = notice.removeprefix("NOT sent: ")
        if (failure != notice
                and (failure.startswith(STAFF_PROBLEM) or (machine == host and announcement))):
            deliveries.append(_machine_not_sent(host, failure, message_kind))
            continue
        if announcement:
            if line.startswith(NOT_REACHED_SUMMARY):
                continue
            omitted = re.fullmatch(r"(?:(\d+) sessions? not sent|Not running, not sent: (\d+) workers) \(no error\)",
                                   line, re.ASCII)
            if omitted:
                deliveries.append(Delivery(OmittedSessions(int(omitted[1] or omitted[2])), "no live session", ""))
                continue
            label, separator, reason = line.partition(NOT_REACHED_STATUS)
            if separator:
                deliveries.append(Delivery(PeerOutput(origin, line, receipt, session=label), "not reached", reason))
                continue
        outcome = _peer_outcome(line)
        if announcement:
            if outcome in ("sent", SENT_AFTER_START):
                sent += 1
            if outcome in ("kept", "held"):
                label, _, detail = line.rpartition(f" - {outcome}")
                reason = outcome + detail
                deliveries.append(Delivery(PeerOutput(origin, line, receipt, session=label), "not reached", reason))
                continue
            if outcome not in ("NOT sent", "skipped"):
                continue
        deliveries.append(Delivery(PeerOutput(origin, line, receipt), outcome, ""))
    if announcement:
        deliveries.append(Delivery(PeerAnnouncementSent(host, sent), "no live session", ""))
    complete = False
    for line in stderr.splitlines():
        if notice_id and line == PEER_REPORT_END + notice_id:
            complete = True
            continue
        if not peer_id or line != PEER_RETRY_PROOF + peer_id:
            deliveries.append(Delivery(PeerOutput(host, line), "no live session", ""))
    if returncode != 0 and not any(delivery.outcome in ("NOT sent", "not reached") for delivery in deliveries):
        deliveries.append(_machine_not_sent(host, f"exit {returncode}", message_kind))
    if returncode != 0 and notice_id and not complete:
        # A peer can stop after it saves a failure and before it prints the report.
        first = deliveries[0]
        assert isinstance(first.recipient, PeerOutput)
        deliveries[0] = first._replace(recipient=replace(first.recipient, recover_notices=True))
    return deliveries


def _machine_not_sent(host: str, why: str, message_kind: SessionMessageKind) -> Delivery:
    """Report a machine-level problem with the roster or delivery."""
    if message_kind is SessionMessageKind.USER_ANNOUNCEMENT:
        return Delivery(PeerOutput(host, f"NOT sent: {why}"), "not reached", why)
    return Delivery(PeerOutput(host, f"NOT sent: {why}"), "NOT sent", "")


def _producer_failure(error: staff.StaffUnreadable) -> Delivery:
    return Delivery(Recipient("producers"), "NOT sent", _staff_problem(error))


def _machine_failure_deliveries(
    host: str, reason: str, texts: Mapping[BroadcastGroup, str], entries: Sequence[roster.RosterEntry],
    membership: staff.StaffSnapshot | staff.StaffUnreadable | None, kind: SessionMessageKind,
) -> list[Delivery]:
    recipients: dict[str, str] = {}
    groups = tuple(group for group in texts if isinstance(group, UnitsOfProduction))
    record = membership if isinstance(membership, staff.StaffSnapshot) else None
    for entry in entries:
        if entry.machine == host and any(selects(group, entry, membership=record) for group in groups):
            shown = roster.shown_name(entry)
            recipients[shown.address] = shown.render()
    if isinstance(membership, staff.StaffSnapshot):
        for runner in membership.find(kind="showrunner"):
            if any(group.address in (f"staff:{runner.id}", f"session:{runner.current_session}") for group in groups):
                for unit in membership.find(kind="unit", parent=runner.id):
                    owner = unit.ownership
                    machine = owner.host if isinstance(owner, staff.RecordedOwnership) else staff.member_machine(unit)
                    if machine and staff.same_worktree_host(machine, host):
                        address = f"session:{unit.current_session}"
                        if f"staff:{unit.id}" not in recipients:
                            _ = recipients.setdefault(address, unit.name)
    if not recipients:
        return [_machine_not_sent(host, reason, kind)]
    if kind is SessionMessageKind.USER_ANNOUNCEMENT:
        deliveries: list[Delivery] = []
        for address, name in recipients.items():
            label = f"{name} [{address}]" if address and address != name else name
            line = f"{label}{NOT_REACHED_STATUS}{reason}"
            deliveries.append(Delivery(PeerOutput(host, line, session=label), "not reached", reason))
        return deliveries
    return [Delivery(Recipient(f"{host}: {name}", address), "NOT sent", reason)
            for address, name in recipients.items()]


def _orchestrate(
    sender: str, texts: Mapping[BroadcastGroup, str], entries: Sequence[roster.RosterEntry],
    identity: roster.SenderIdentity, scope: roster.RosterScope,
    membership: staff.StaffSnapshot | staff.StaffUnreadable | None, message_kind: SessionMessageKind, delivery_id: str,
    *, retry_only: bool = False, resolution_entries: Sequence[roster.RosterEntry] = (),
    machine_failures: Mapping[str, str] | None = None, roster_problems: Sequence[str] = (),
) -> list[Delivery]:
    if not texts:
        return []
    failures: dict[str, list[str]] = {}
    recover_notices = False
    pending_reports: dict[str, str] = {}
    here_texts = _machine_texts(texts, here=True)
    peer_texts = _machine_texts(texts, here=False)
    deliveries: list[Delivery] = []
    machine_failures = dict(machine_failures or {})
    here = roster.machine_name()
    host = roster.remote.other_machine() if isinstance(scope, roster.AllMachines) else ""
    reported_here = False
    producer_names: dict[str, str] = {}
    record = membership if isinstance(membership, staff.StaffSnapshot) else None
    if record is not None:
        producer_names = {row.current_session: row.name for row in record.find(kind="producer")}
    elif not retry_only:
        try:
            record = staff.local_snapshot()
        except staff.StaffUnreadable:
            pass
    with ThreadPoolExecutor(max_workers=2) as pool:
        peer = None
        if host and peer_texts and host not in machine_failures:
            share_id = retry_only or _peer_has_recorded_tests(host, membership) or any(
                _recorded_test_recipient(entry, record) and not roster.is_sender(entry, identity)
                and _eligible_recipient(entry, message_kind, producer=_native_id(entry) in producer_names)
                and any(selects(group, entry, producer_names, membership=record) for group in here_texts)
                for entry in entries
            )
            if message_kind is SessionMessageKind.ORDINARY and not retry_only:
                from scripts.message import send as message_send
                for body in dict.fromkeys(peer_texts.values()):
                    digest = hashlib.sha256(body.encode()).hexdigest()
                    pending_reports[body] = f"broadcast:{delivery_id}:{digest}"
                    message_send.save_broadcast_failure("", sender, body, pending_reports[body],
                                                        reason=message_send.REMOTE_BROADCAST)
            peer = pool.submit(_remote_broadcast, sender, peer_texts, message_kind,
                               delivery_id if share_id else "", retry_only=retry_only,
                               notice_id=delivery_id if message_kind is SessionMessageKind.ORDINARY and not retry_only else "",
                               initiator_staff_failure=machine_failures.get(here, ""))
        if here not in machine_failures:
            if isinstance(membership, staff.StaffUnreadable):
                if Producers() in here_texts:
                    deliveries.append(_producer_failure(membership))
                    del here_texts[Producers()]
                if message_kind is SessionMessageKind.USER_ANNOUNCEMENT:
                    for group in here_texts:
                        if isinstance(group, (Showrunners, UnitDirectors)) and not any(
                                selects(group, entry) for entry in entries):
                            deliveries.append(Delivery(Recipient(_group_name(group)), "not reached",
                                "the roster cannot identify recipients while staff membership is unreadable"))
            deliveries.extend(_broadcast(sender, here_texts, entries, scope, producer_names, message_kind,
                                         delivery_id, identity, retry_only=retry_only, membership=record,
                                         roster_problems=roster_problems, failures=failures))
        if peer is not None:
            staff_failure_prefix = f"NOT sent: {STAFF_PROBLEM}"
            for delivery in peer.result():
                recipient = delivery.recipient
                if isinstance(recipient, PeerOutput):
                    recover_notices |= recipient.recover_notices
                    if recipient.host == host and recipient.line.startswith(PEER_NOTICE):
                        digest, _, address = recipient.line.removeprefix(PEER_NOTICE).partition(" ")
                        body = next((text for text in peer_texts.values() if hashlib.sha256(text.encode()).hexdigest() == digest), None)
                        if body is not None and address:
                            failures.setdefault(body, []).append(f"{host} {address}")
                            continue
                    if recipient.host == here:
                        reported_here = True
                    elif recipient.host == host and recipient.line.startswith(staff_failure_prefix):
                        _ = machine_failures.setdefault(host, recipient.line.removeprefix("NOT sent: "))
                        continue
                deliveries.append(delivery)
    if recover_notices:
        from scripts.message import send as message_send
        for body, receipt in pending_reports.items():
            message_send.defer_broadcast_notice(", ".join(failures.pop(body, [])), sender, body, receipt)
    else:
        for body in pending_reports:
            _ = failures.setdefault(body, [])
    if notice_id := os.environ.get("BROADCAST_NOTICE_ID"):
        lines = [f"{PEER_NOTICE}{hashlib.sha256(body.encode()).hexdigest()} {address}"
                 for body, addresses in failures.items() for address in addresses]
        try:
            lines = save_peer_notices(notice_id, lines, complete=True)
        except (OSError, ValueError) as error:
            if failures:
                print(f"Cannot save the peer notice. A local reader gets the notice. {error}", file=sys.stderr)
        else:
            for line in lines:
                print(line, file=sys.stderr)
            print(PEER_REPORT_END + notice_id, file=sys.stderr)
            failures.clear()
    for body, addresses in failures.items():
        from scripts.message import send as message_send
        digest = hashlib.sha256(body.encode()).hexdigest()
        _ = message_send.finish_broadcast_notice(", ".join(addresses), sender, body, f"broadcast:{delivery_id}:{digest}",
                                                 record or staff.StaffSnapshot(()))
    for machine, reason in machine_failures.items():
        if machine != here or not reported_here:
            deliveries.extend(_machine_failure_deliveries(
                machine, reason, texts, resolution_entries, membership, message_kind))
    return deliveries


@dataclass(frozen=True)
class DirectorRestart:
    """The result of one resume of a stopped unit director."""

    name: str
    code: int
    output: str


DIRECTOR_ORDER: tuple[staff.Kind, ...] = ("producer", "showrunner", "unit")


def _stopped(row: staff.StaffRow) -> bool:
    return (isinstance(row.paused, staff.Paused) or isinstance(row.exited, staff.Exited)
            or isinstance(row.resume_pending, staff.ResumePending))


def stopped_directors(record: staff.StaffSnapshot) -> tuple[staff.StaffRow, ...]:
    """Current producers, showrunners and unit directors that a hold stops, each parent before its members."""
    return tuple(sorted((row for kind in DIRECTOR_ORDER for row in staff.active(record, kind) if _stopped(row)),
                        key=lambda row: (DIRECTOR_ORDER.index(row.kind), len(investigation.owner_chain(row.id, record)))))


def restart_stopped_directors() -> list[DirectorRestart]:
    """Resume each stopped director through the agents resume path (List 2695).

    A parent resume also resumes the paused members of its tree, so each row is read again before its own resume.
    """
    try:
        record = staff.initial_snapshot()
    except (OSError, ValueError, staff.StaffRefused) as error:
        return [DirectorRestart("directors", 1, f"staff read failed: {' '.join(str(error).split())}")]
    restarts: list[DirectorRestart] = []
    for row in stopped_directors(record):
        try:
            current = staff.initial_snapshot().by_id(row.id)
        except (OSError, ValueError, staff.StaffRefused):
            current = row
        if current is None or not _stopped(current):
            continue
        done = subprocess.run([str(session_send.PYTHON_LAUNCHER), str(AGENTS), "resume", f"--why={UNPAUSE_WHY}",
                               "--", str(row.id)], capture_output=True, text=True, check=False)
        restarts.append(DirectorRestart(row.name, done.returncode, " ".join(f"{done.stdout}\n{done.stderr}".split())))
    return restarts


def _report_restarts(restarts: Sequence[DirectorRestart]) -> bool:
    for restart in restarts:
        if restart.code:
            _terminal_line(f"{restart.name}: restart failed: {restart.output or f'exit {restart.code}'}", "1;91")
        else:
            _terminal_line(f"Restarted {restart.name}.", "1")
    if not restarts:
        _terminal_line("No director was paused or exited.", "1")
    return not any(restart.code for restart in restarts)


def main(arguments: list[str]) -> int:
    if len(arguments) == 2 and arguments[0] == "--read-notices":
        try:
            print(json.dumps(completed_peer_notices(arguments[1])))
        except (OSError, ValueError):
            return 1
        return 0
    started = time.monotonic()
    pairs: list[tuple[str, str]] = []
    sender = ""
    scope: roster.RosterScope = roster.AllMachines()
    message_kind = SessionMessageKind.ORDINARY
    production_pending = False
    unpause = False
    index = 0
    while index < len(arguments):
        flag = arguments[index]
        if flag == "--here":
            scope = roster.ThisMachine()
            index += 1
            continue
        if flag == "--announcement":
            message_kind = SessionMessageKind.USER_ANNOUNCEMENT
            index += 1
            continue
        if flag == "--unpause":
            unpause = True
            index += 1
            continue
        if index + 1 >= len(arguments) or flag not in FLAGS.keys() | {
                "--of", "--resolved-unit", "--production", "--resolved-production", "--from"}:
            print(USAGE, file=sys.stderr)
            return 2
        value = arguments[index + 1]
        if flag == "--from":
            sender = value
        else:
            pairs.append((flag, value))
            if flag == "--production":
                production_pending = True
            elif flag == "--units":
                production_pending = False
        index += 2
    if (not sender or not any(flag in FLAGS for flag, _ in pairs) or production_pending
            or (unpause and (message_kind is not SessionMessageKind.USER_ANNOUNCEMENT
                             or any(flag in ("--production", "--of") for flag, _ in pairs)))):
        print(USAGE, file=sys.stderr)
        return 2
    if os.environ.get("BROADCAST_RECOVER_PROOF") == "1" and (saved_id := os.environ.get("BROADCAST_DELIVERY_ID")):
        proof = _read_peer_proof(saved_id)
        try:
            notices = completed_peer_notices(saved_id)
            notices_saved = True
        except (OSError, ValueError):
            notices = []
            notices_saved = False
        if proof is None and not notices_saved:
            return 1
        dispositions: list[str] = []
        if proof is not None:
            try:
                dispositions = cast(list[str], json.loads(_peer_proof_path(saved_id).with_suffix(".results.json").read_text()))
            except (OSError, ValueError):
                dispositions = [f"{name} - legacy delivery outcome is unknown" for name in proof.legacy]
        print(json.dumps({"id": saved_id, "proof": proof is not None, "notices_saved": notices_saved,
                          "dispositions": dispositions + notices}))
        return 0
    restarted = _report_restarts(restart_stopped_directors()) if unpause else True
    identity = roster.sender_identity(os.environ)
    announcement = message_kind is SessionMessageKind.USER_ANNOUNCEMENT
    producer_group_selected = any(flag == "--producers" for flag, _ in pairs)
    production_scope = any(flag in ("--production", "--resolved-production") for flag, _ in pairs)
    unit_scope = any(flag == "--of" for flag, _ in pairs)
    membership = _broadcast_membership(announcement or production_scope or producer_group_selected,
                                       announcement=announcement)
    here = roster.machine_name()
    machine_failures: dict[str, str] = {}
    roster_problems: Sequence[str] = ()
    if production_scope or unit_scope:
        report_staff_failures = announcement or production_scope
        if report_staff_failures and isinstance(membership, staff.StaffUnreadable):
            machine_failures[here] = _staff_problem(membership)
        result = _read_roster(scope, membership)
        if production_scope and result.problems and all(
            isinstance(problem, roster.UnreadableSessionRecordProblem) for problem in result.problems
        ):
            time.sleep(sessions.retry_policy().registry_delay_seconds)
            result = _read_roster(scope, membership)
        _print_roster_diagnostics(result)
        host = roster.remote.other_machine()
        not_reached = "not reached:"
        failures: list[str] = []
        unreached: set[str] = set()
        for problem in result.problems:
            peer_problem = problem.removeprefix(f"{host}: ")
            if report_staff_failures and problem.startswith(STAFF_PROBLEM):
                _ = machine_failures.setdefault(here, problem)
            elif isinstance(problem, roster.PeerNotReachedProblem):
                # A machine that is off does not stop the send to this machine's members.
                _ = machine_failures.setdefault(host, peer_problem.removeprefix(not_reached).lstrip())
                unreached.add(host)
            elif peer_problem != problem and report_staff_failures and peer_problem.startswith(STAFF_PROBLEM):
                _ = machine_failures.setdefault(host, peer_problem)
            elif production_scope or problem.startswith(f"{host}: {not_reached}"):
                failures.append(problem)
        if production_scope and unit_scope:
            failures.extend(reason for machine, reason in machine_failures.items() if machine not in unreached)
        if failures:
            # Other roster problems prevent proof of group membership.
            failed = [_machine_not_sent(machine, reason, message_kind) for machine, reason in machine_failures.items()]
            if not failed and producer_group_selected and isinstance(membership, staff.StaffUnreadable):
                failed.append(_producer_failure(membership))
            if not failed or not production_scope:
                failed.append(Delivery(PeerOutput(host, f"NOT sent: {failures[0]}"), "NOT sent", ""))
            _ = report(failed)
            return 1
        if production_scope and isinstance(scope, roster.ThisMachine) and isinstance(membership, staff.StaffSnapshot):
            if initiator_failure := os.environ.get("BROADCAST_INITIATOR_STAFF_FAILURE"):
                machine_failures[host] = initiator_failure
        unit_entries = result.entries
        entries = [entry for entry in unit_entries if entry.machine == here]
    else:
        result = _read_roster(roster.ThisMachine(), membership, allow_unreadable_staff=announcement)
        _print_roster_diagnostics(result)
        entries = result.entries
        if announcement:
            roster_problems = result.problems
        unit_entries = entries
    texts: dict[BroadcastGroup, str] = {}
    workers: Workers | WorkersOfUnit = Workers()
    units: UnitDirectors | UnitsOfProduction | ProductionTargetOnPeer = UnitDirectors()
    scope_pending = False
    production_pending = False
    try:
        for flag, text in pairs:
            if flag in ("--of", "--resolved-unit"):
                if flag == "--resolved-unit":
                    workers = WorkersOfUnit(*cast(tuple[str, str, str, str], json.loads(text)))
                elif machine_failures:
                    workers = _unit_with_partial_roster(text, unit_entries,
                                                        membership if membership is not None else _broadcast_membership(True))
                else:
                    workers = _unit_group(text, unit_entries)
                scope_pending = True
                continue
            if flag in ("--production", "--resolved-production"):
                if flag == "--resolved-production":
                    units = UnitsOfProduction(*cast(tuple[str, str], json.loads(text)))
                elif isinstance(membership, staff.StaffUnreadable) and isinstance(scope, roster.AllMachines):
                    units = ProductionTargetOnPeer(text)
                elif machine_failures:
                    units = _production_with_partial_roster(text, unit_entries, membership)
                else:
                    units = _production_group(text, unit_entries)
                production_pending = True
                continue
            group = workers if flag == "--workers" else units if flag == "--units" else FLAGS[flag]
            if flag == "--workers":
                scope_pending = False
            if flag == "--units":
                production_pending = False
            _ = texts.pop(group, None)
            texts[group] = text
        if scope_pending or production_pending:
            print(USAGE, file=sys.stderr)
            return 2
    except ValueError as error:
        print(f"broadcast: {error}", file=sys.stderr)
        if machine_failures:
            _ = report([_machine_not_sent(machine, reason, message_kind)
                        for machine, reason in machine_failures.items()])
            return 1
        return 2
    supplied_id = os.environ.get("BROADCAST_DELIVERY_ID")
    peer = bool(os.environ.get("BROADCAST_CLOSING_MACHINES"))
    retry_only = bool(supplied_id) and (not peer or os.environ.get("BROADCAST_RETRY_ONLY") == "1")
    delivery_id = supplied_id or os.environ.get("BROADCAST_NOTICE_ID") or uuid4().hex
    deliveries = _orchestrate(sender, texts, entries, identity, scope, membership, message_kind, delivery_id,
                              retry_only=retry_only, resolution_entries=unit_entries,
                              machine_failures=machine_failures, roster_problems=roster_problems)
    human_announcement = announcement and not peer
    every = _report_announcement(deliveries) if human_announcement else report(deliveries)
    if not every and (retry_id := _retry_delivery_id(deliveries)):
        if peer:
            print(PEER_RETRY_PROOF + retry_id, file=sys.stderr)
        else:
            proof = ("BROADCAST_REQUIRE_PROOF=1",) if any(isinstance(delivery.recipient, PeerOutput)
                                                         and delivery.recipient.recovered_proof for delivery in deliveries) else ()
            command = ["env", f"BROADCAST_DELIVERY_ID={retry_id}", *proof, str(session_send.PYTHON_LAUNCHER),
                       str(Path(__file__).resolve()), *arguments]
            print(RETRY_LINE + shlex.join(command))
    sent = sum(delivery.recipient.count if isinstance(delivery.recipient, PeerAnnouncementSent)
               else int(delivery.outcome in ("sent", SENT_AFTER_START)) for delivery in deliveries)
    if human_announcement:
        _terminal_line(f"Sent to {sent} sessions.", "1;92" if every else "1")
    else:
        kept = sum(delivery.outcome == "kept" for delivery in deliveries)
        saved = f", {kept} kept for later delivery" if kept else ""
        print(f"{sent} sent{saved} in {time.monotonic() - started:.0f} s")
        print(ending(texts, scope))
    return 0 if every and restarted else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
