#!/usr/bin/env python3
"""Send roster groups a message, with one concurrent delivery per recipient.

  broadcast.py [--here] [--announcement] --from NAME (--all TEXT | --producers TEXT | --showrunners TEXT | [--production SHOWRUNNER] --units TEXT |
                           --agents TEXT | [--of UNIT] --workers TEXT | --top-level TEXT)...

Overlapping groups receive the text of the last selecting flag. The sender is
left out by session or Codex thread identity. Every message names its groups so
recipients know it was sent directly. Use --announcement for a message from
the user. The send passes through pause, batch and review holds. The report
names each session the announcement did not reach.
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
from collections.abc import Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, NamedTuple, cast
from uuid import uuid4

MESSAGE = Path(__file__).resolve().parent.parent / "message"
from scripts.message import roster  # noqa: E402
from scripts.lib import atomic_file, names as display_names  # noqa: E402
from scripts.message import send_result, session_send, sessions
from scripts.message.review_hold import SessionMessageKind
from scripts.production import staff
from scripts.production.development_roles import is_test_role

SEND = Path(os.environ.get("BROADCAST_SEND") or session_send.SEND_SCRIPT)
RETRY_LINE = "Retry with: "
PEER_RETRY_PROOF = "BROADCAST_RETRYABLE="
USAGE = ("usage: broadcast.py [--here] [--announcement] --from <your session> (--all TEXT | --producers TEXT | --showrunners TEXT | [--production SHOWRUNNER] --units TEXT"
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
    """Every worker and freestanding session, Claude or Codex."""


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
Outcome = Literal["sent", "kept", "held", "skipped", "no live session", "NOT sent", "not reached"]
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


class Recipient(NamedTuple):
    session: str
    address: str = ""
    delivery_id: str = ""


@dataclass(frozen=True)
class PeerOutput:
    host: str
    line: str
    delivery_id: str = ""
    recovered_proof: bool = False


@dataclass(frozen=True)
class GroupWithoutMembers:
    group: BroadcastGroup


class Delivery(NamedTuple):
    recipient: Recipient | PeerOutput | GroupWithoutMembers
    outcome: Outcome
    detail: str


def _broadcast_membership(requested: bool) -> staff.StaffSnapshot | staff.StaffUnreadable | None:
    if not requested:
        return None
    try:
        return staff.initial_snapshot()
    except staff.StaffUnreadable as error:
        return error


def _read_roster(
    scope: roster.RosterScope, membership: staff.StaffSnapshot | staff.StaffUnreadable | None,
) -> roster.Roster:
    if isinstance(membership, staff.StaffUnreadable):
        peer = roster.peer_roster(os.environ) if isinstance(scope, roster.AllMachines) else roster.Roster([], [])
        reason = " ".join(str(membership).split())
        return replace(peer, problems=[f"{STAFF_PROBLEM}{reason}", *peer.problems])
    return roster.roster(os.environ, scope, membership=membership)


def recipients(
    membership: staff.StaffSnapshot | staff.StaffUnreadable | None = None,
) -> list[roster.RosterEntry]:
    """Read the roster once, retaining readable rows when a source fails."""
    result = _read_roster(roster.ThisMachine(), membership)
    for problem in result.diagnostics:
        print(f"broadcast: roster: {problem}", file=sys.stderr)
    return result.entries


def _native_id(entry: roster.RosterEntry) -> str:
    if isinstance(entry.thread, roster.CodexThread):
        return entry.thread.thread_id
    if isinstance(entry.session, roster.ClaudeSession):
        return entry.session.session_id
    return ""


def selects(group: BroadcastGroup, entry: roster.RosterEntry, producer_sessions: Collection[str] = (), *,
            membership: staff.StaffSnapshot | None = None) -> bool:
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
            return entry.role in ("worker", "freestanding")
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


def _send(session: str, sender: str, text: str, message_kind: SessionMessageKind, *options: str) -> tuple[Outcome, str]:
    if message_kind is SessionMessageKind.USER_ANNOUNCEMENT:
        options = (*options, "--announcement")
    return _send_message(session, sender, text, *options)


def _send_message(session: str, sender: str, text: str, *options: str) -> tuple[Outcome, str]:
    done = subprocess.run(session_send.send_argv("--to", session, "--from", sender, *options, "--text", text, send_script=SEND, urgent=False),
                          capture_output=True, text=True, check=False)
    result = send_result.send_outcome(done.returncode, done.stdout)
    announcement = "--announcement" in options
    qualified = "--delivery-id" in options
    if isinstance(result, send_result.ConfirmedSendOutcome):
        outcome = result.header.outcome
        detail = result.header.detail
        if outcome == "sent":
            return "sent", ""
        if qualified and outcome == "skipped":
            from scripts.message.send import BROADCAST_RECIPIENT_CHANGED, is_once_accepted_skip
            if is_once_accepted_skip(detail) or ("--broadcast-retry" in options and detail == BROADCAST_RECIPIENT_CHANGED):
                return "skipped", detail
        if qualified and outcome == "queued" and not announcement:
            return "kept", detail
        if outcome == "kept":
            address_prefix = f"{session} is "
            if detail.startswith(address_prefix):
                detail = detail.removeprefix(address_prefix).partition(";")[0]
            if announcement:
                return "not reached", " ".join(f"kept: {detail}".split())
            return "kept", detail
        if announcement:
            return "not reached", " ".join(f"{outcome}: {detail}".split())
        if not qualified and outcome in ("skipped", "replaced"):
            return "skipped", detail
    if announcement:
        detail = " ".join((done.stdout or done.stderr).split())
        reason = f"send did not confirm delivery (exit {done.returncode})"
        return "not reached", f"{reason}: {detail}" if detail else reason
    if SEND != session_send.SEND_SCRIPT and done.returncode == 0 and not done.stdout.strip():
        return "sent", ""
    return "NOT sent", (done.stdout or done.stderr).strip() or f"exit {done.returncode}"


def send(session: str, sender: str, text: str, *options: str) -> str:
    """Return a delivery error or an empty string for an accepted message."""
    outcome, detail = _send_message(session, sender, text, *options)
    return (detail or outcome) if outcome in ("skipped", "NOT sent", "not reached") else ""


def _unreachable(entry: roster.RosterEntry, reach: roster.CannotReceiveMessages) -> str:
    if entry.reach != reach:
        raise ValueError("refusal reach must belong to its row")
    return f"send.py: {roster.cannot_receive_message_text(entry)}"


def _recorded_test_recipient(entry: roster.RosterEntry) -> bool:
    return bool(entry.staff_address) and is_test_role(entry.name)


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
                     closing: str, *, origin: bool = False) -> bool:
    if not origin and any(is_test_role(entry.name) and not receipt for entry, _, _, receipt in chosen):
        return False
    recipients = {entry.staff_address: f"{text}\n\n{closing}" for entry, text, _, receipt in chosen if receipt}
    if not recipients:
        return False
    legacy = [entry.name for entry, _, _, receipt in chosen if not receipt]
    path = _peer_proof_path(delivery_id, origin=origin)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not atomic_file.create_text_atomic(path, json.dumps({"recipients": recipients, "legacy": legacy, "request": request})):
        if _read_peer_proof(delivery_id, origin=origin) != PeerBroadcastProof(recipients, tuple(legacy), request):
            raise ValueError("The saved broadcast recipient proof changed.")
    return True


def _retry_peer_proof(sender: str, kind: SessionMessageKind, delivery_id: str,
                      proof: PeerBroadcastProof, scope: roster.RosterScope) -> list[Delivery]:
    deliveries: list[Delivery] = []
    for address, text in proof.recipients.items():
        try:
            options = ("--delivery-id", f"broadcast:{delivery_id}:{address}", "--broadcast-retry")
            if isinstance(scope, roster.ThisMachine) and not os.environ.get("BROADCAST_CLOSING_MACHINES"):
                options = (*options, "--here")
            outcome, detail = _send(address, sender, text, kind, *options)
        except OSError as error:
            outcome, detail = "NOT sent", str(error)
        deliveries.append(Delivery(Recipient(address, delivery_id=delivery_id), outcome, detail))
    return deliveries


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
    return any(is_test_role(row.name) and isinstance(row.ownership, staff.RecordedOwnership)
               and staff.worktree_host(row.ownership.host) == staff.worktree_host(host) for row in record.rows)


def _broadcast(
    sender: str, texts: Mapping[BroadcastGroup, str], entries: Sequence[roster.RosterEntry],
    scope: roster.RosterScope, producer_names: Mapping[str, str], message_kind: SessionMessageKind, delivery_id: str,
    *, retry_only: bool = False, membership: staff.StaffSnapshot | None = None,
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
            return _retry_peer_proof(sender, message_kind, delivery_id, proof, scope)
        if peer and os.environ.get("BROADCAST_REQUIRE_PROOF") == "1":
            return [Delivery(Recipient("saved broadcast"), "NOT sent", "The peer has no saved recipient proof.")]
        return []
    chosen: list[tuple[roster.RosterEntry, str, bool, str]] = []
    producer_addresses: set[str] = set()
    staff_recipients: set[str] = set()
    for entry in entries:
        recorded_test = _recorded_test_recipient(entry)
        if entry.staff_address and not recorded_test:
            entry = replace(entry, staff_address="")
        groups = [group for group in texts if selects(group, entry, producer_names, membership=membership)]
        if not groups:
            continue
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

    proof_failure: list[Delivery] = []
    try:
        retryable = _save_peer_proof(delivery_id, _peer_request(sender, texts, message_kind), chosen, last, origin=not peer)
    except (OSError, ValueError) as error:
        retryable = False
        proof_failure.append(Delivery(Recipient("broadcast recipient proof"), "NOT sent", str(error)))

    def deliver(chosen_entry: tuple[roster.RosterEntry, str, bool, str]) -> Delivery:
        entry, text, is_producer, receipt = chosen_entry
        shown = roster.shown_name(entry)
        recipient = Recipient(shown.render(), shown.address, delivery_id if receipt and retryable else "")
        match entry.reach:
            case roster.CannotReceiveMessages():
                if announcement and (
                    isinstance(entry.session, roster.ClaudeSession) or not isinstance(entry.pane, roster.NoHerdrPane)
                ):
                    return Delivery(recipient, "not reached", " ".join(entry.reach.reason.split()))
                if receipt:
                    return Delivery(recipient, "NOT sent", _unreachable(entry, entry.reach))
                return Delivery(recipient, "no live session", _unreachable(entry, entry.reach))
            case roster.Messageable(address):
                try:
                    options = ("--here",)
                    if receipt:
                        address = entry.staff_address
                        options = ("--delivery-id", receipt)
                        if isinstance(scope, roster.ThisMachine) and not os.environ.get("BROADCAST_CLOSING_MACHINES"):
                            options = (*options, "--here")
                    outcome, detail = _send(address, sender, f"{text}\n\n{last}", message_kind, *options)
                except OSError as error:
                    if announcement:
                        return Delivery(recipient, "not reached", " ".join(str(error).split()))
                    return Delivery(recipient, "NOT sent", str(error))
                if outcome == "kept" and is_producer:
                    return Delivery(Recipient(producer_names[_native_id(entry)], address, recipient.delivery_id),
                                    "held", detail)
                return Delivery(recipient, outcome, detail)

    with ThreadPoolExecutor(max_workers=AT_ONCE) as pool:
        results = list(pool.map(deliver, chosen))
    if peer and retryable:
        _save_peer_dispositions(delivery_id, chosen, results)
    return [*results, *proof_failure]


def broadcast(
    sender: str, texts: Mapping[BroadcastGroup, str], *, scope: roster.RosterScope = roster.ALL_MACHINES,
) -> list[Delivery]:
    """The same local and peer orchestration used by the command line."""
    identity = roster.sender_identity(os.environ)
    membership = _broadcast_membership(any(isinstance(group, (Producers, UnitsOfProduction)) for group in texts))
    return _orchestrate(sender, texts, recipients(membership), identity, scope, membership,
                        SessionMessageKind.ORDINARY, uuid4().hex)


def report(deliveries: list[Delivery]) -> bool:
    """Print each delivery and list the sessions the announcement did not reach."""
    not_reached: list[str] = []
    for recipient, outcome, detail in deliveries:
        match recipient:
            case PeerOutput(host, line):
                print(f"{host}: {line}")
                if outcome == "not reached":
                    not_reached.append(f"{host} ({detail})")
            case GroupWithoutMembers(group):
                print(f"{_group_name(group)} - none on this machine")
            case Recipient(session, address):
                label = f"{session} [{address}]" if address and address != session else session
                print(f"{label} - {outcome}" + (f": {detail}" if detail else ""))
                if outcome == "not reached":
                    not_reached.append(f"{label} ({detail})")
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
    directors = [(entry, address) for entry in entries if entry.role == "unit director"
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


def _production_group(target: str, entries: Sequence[roster.RosterEntry]) -> UnitsOfProduction:
    showrunners = [(entry, address) for entry in entries if entry.role == "showrunner"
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


def _production_with_missing_staff(
    target: str, entries: Sequence[roster.RosterEntry], membership: staff.StaffSnapshot | staff.StaffUnreadable | None,
) -> UnitsOfProduction:
    if target.startswith(("session:", "staff:")):
        return _production_group(target, entries)
    if not isinstance(membership, staff.StaffSnapshot) or membership.completeness is not staff.StaffCompleteness.COMPLETE:
        raise ValueError(f"cannot prove production {target} without staff membership")
    matches = [row for row in membership.find(kind="showrunner")
               if row.name == target]
    if len(matches) != 1:
        raise ValueError(f"cannot prove a unique production for {target}")
    runner = matches[0]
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
        if status in {"sent", "kept", "held", "skipped", "NOT sent", "no live session"}:
            return cast(Outcome, status)
    return "no live session"


def _remote_broadcast(sender: str, texts: Mapping[BroadcastGroup, str], message_kind: SessionMessageKind,
                      delivery_id: str, *, retry_only: bool = False, initiator_staff_failure: str = "") -> list[Delivery]:
    host = roster.remote.other_machine()
    here = roster.machine_name()
    environment = ["env", "-u", "CODEX_THREAD_ID", "-u", "CLAUDE_CODE_SESSION_ID"]
    if delivery_id:
        environment.append(f"BROADCAST_DELIVERY_ID={delivery_id}")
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

    def lost_reply(why: str) -> list[Delivery]:
        failed = _machine_not_sent(host, why, message_kind)
        if not delivery_id:
            return [failed]
        probe = shlex.join([*environment, "BROADCAST_RECOVER_PROOF=1"]) + script + arguments
        try:
            answer = subprocess.run(["ssh", "-o", "BatchMode=yes", host, probe],
                                    capture_output=True, text=True, timeout=120, check=False)
            if answer.returncode or not answer.stdout:
                return [failed]
            fields = cast(dict[str, object], json.loads(answer.stdout))
            if fields["id"] != delivery_id:
                return [failed]
            legacy = cast(list[str], fields["dispositions"])
        except (OSError, subprocess.TimeoutExpired, KeyError, ValueError):
            return [failed]
        warnings = [Delivery(PeerOutput(host, line), _peer_outcome(line), "") for line in legacy]
        assert isinstance(failed.recipient, PeerOutput)
        return [failed._replace(recipient=replace(failed.recipient, delivery_id=delivery_id, recovered_proof=True)), *warnings]

    try:
        done = subprocess.run(["ssh", "-o", "BatchMode=yes", host, command],
                              capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        why = "timed out" if isinstance(error, subprocess.TimeoutExpired) else str(error).splitlines()[0]
        return lost_reply(why)
    if done.returncode == 255:
        why = (done.stderr or done.stdout or "not reached").strip().splitlines()[0]
        return lost_reply(why)
    deliveries: list[Delivery] = []
    peer_ids = [
        line.removeprefix(PEER_RETRY_PROOF) for line in done.stderr.splitlines() if line.startswith(PEER_RETRY_PROOF)
    ]
    peer_id = ""
    if len(peer_ids) == 1:
        candidate = peer_ids[0]
        if candidate == delivery_id or (not delivery_id and re.fullmatch(r"[0-9a-f]{32}", candidate)):
            peer_id = candidate
    for line in done.stdout.splitlines():
        origin = host
        if (initiator_staff_failure and line.startswith(f"{here}: ")
                and line.endswith(f": {initiator_staff_failure}")):
            origin = here
            line = line.removeprefix(f"{here}: ")
            if line == f"NOT sent: {initiator_staff_failure}":
                deliveries.append(_machine_not_sent(here, initiator_staff_failure, message_kind))
                continue
        if message_kind is SessionMessageKind.USER_ANNOUNCEMENT:
            if line.startswith(NOT_REACHED_SUMMARY):
                continue
            label, separator, reason = line.partition(NOT_REACHED_STATUS)
            if separator:
                deliveries.append(Delivery(Recipient(f"{origin}: {label}", delivery_id=peer_id if origin == host else ""),
                                           "not reached", reason))
                continue
        deliveries.append(Delivery(PeerOutput(origin, line, peer_id if origin == host else ""), _peer_outcome(line), ""))
    for line in done.stderr.splitlines():
        if not peer_id or line != PEER_RETRY_PROOF + peer_id:
            deliveries.append(Delivery(PeerOutput(host, line), "no live session", ""))
    if done.returncode != 0 and not any(delivery.outcome in ("NOT sent", "not reached") for delivery in deliveries):
        deliveries.append(_machine_not_sent(host, f"exit {done.returncode}", message_kind))
    return deliveries


def _machine_not_sent(host: str, why: str, message_kind: SessionMessageKind) -> Delivery:
    """A machine that took no part: an announcement names it among the sessions not reached."""
    if message_kind is SessionMessageKind.USER_ANNOUNCEMENT:
        return Delivery(PeerOutput(host, f"NOT sent: {why}"), "not reached", why)
    return Delivery(PeerOutput(host, f"NOT sent: {why}"), "NOT sent", "")


def _producer_failure(error: staff.StaffUnreadable) -> Delivery:
    return Delivery(Recipient("producers"), "NOT sent", f"staff membership: {error}")


def _staff_failure_deliveries(
    host: str, reason: str, texts: Mapping[BroadcastGroup, str], entries: Sequence[roster.RosterEntry],
    membership: staff.StaffSnapshot | staff.StaffUnreadable | None, kind: SessionMessageKind,
) -> list[Delivery]:
    outcome: Outcome = "not reached" if kind is SessionMessageKind.USER_ANNOUNCEMENT else "NOT sent"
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
    return [Delivery(Recipient(f"{host}: {name}", address), outcome, reason)
            for address, name in recipients.items()]


def _orchestrate(
    sender: str, texts: Mapping[BroadcastGroup, str], entries: Sequence[roster.RosterEntry],
    identity: roster.SenderIdentity, scope: roster.RosterScope,
    membership: staff.StaffSnapshot | staff.StaffUnreadable | None, message_kind: SessionMessageKind, delivery_id: str,
    *, retry_only: bool = False, resolution_entries: Sequence[roster.RosterEntry] = (),
    staff_failures: Mapping[str, str] | None = None,
) -> list[Delivery]:
    if not texts:
        return []
    here_texts = _machine_texts(texts, here=True)
    peer_texts = _machine_texts(texts, here=False)
    candidates = [
        entry for entry in entries
        if (entry.role != "worker" or isinstance(entry.reach, roster.Messageable))
        and not roster.is_sender(entry, identity)
    ]
    deliveries: list[Delivery] = []
    staff_failures = staff_failures or {}
    here = roster.machine_name()
    host = roster.remote.other_machine() if isinstance(scope, roster.AllMachines) else ""
    reported_here = False
    producer_names: dict[str, str] = {}
    record = membership if isinstance(membership, staff.StaffSnapshot) else None
    if record is not None:
        producer_names = {row.current_session: row.name for row in record.find(kind="producer")}
    with ThreadPoolExecutor(max_workers=2) as pool:
        peer = None
        if host and peer_texts and host not in staff_failures:
            share_id = retry_only or _peer_has_recorded_tests(roster.remote.other_machine(), membership) or any(
                _recorded_test_recipient(entry)
                and any(selects(group, entry, producer_names, membership=record) for group in here_texts)
                for entry in candidates
            )
            peer = pool.submit(_remote_broadcast, sender, peer_texts, message_kind,
                               delivery_id if share_id else "", retry_only=retry_only,
                               initiator_staff_failure=staff_failures.get(here, ""))
        if isinstance(membership, staff.StaffUnreadable) and Producers() in here_texts:
            deliveries.append(_producer_failure(membership))
            del here_texts[Producers()]
        if here not in staff_failures:
            deliveries.extend(_broadcast(sender, here_texts, candidates, scope, producer_names, message_kind,
                                         delivery_id, retry_only=retry_only, membership=record))
        if not retry_only and here not in staff_failures:
            for group in here_texts:
                if not any(selects(group, entry, producer_names, membership=record) for entry in candidates):
                    deliveries.append(Delivery(GroupWithoutMembers(group), "no live session", ""))
        if peer is not None:
            for delivery in peer.result():
                recipient = delivery.recipient
                if ((isinstance(recipient, PeerOutput) and recipient.host == here)
                        or (isinstance(recipient, Recipient) and recipient.session.startswith(f"{here}: "))):
                    reported_here = True
                prefix = f"{host}: NOT sent: {STAFF_PROBLEM}"
                legacy_prefix = f"{here}: NOT sent: {STAFF_PROBLEM}"
                if (isinstance(recipient, PeerOutput) and recipient.line.startswith((prefix, legacy_prefix))
                        and any(isinstance(group, UnitsOfProduction) for group in peer_texts)):
                    deliveries.extend(_staff_failure_deliveries(
                        host, STAFF_PROBLEM + recipient.line.split(STAFF_PROBLEM, 1)[1], peer_texts,
                        resolution_entries, membership, message_kind))
                else:
                    deliveries.append(delivery)
    for machine, reason in staff_failures.items():
        if machine != here or not reported_here:
            deliveries.extend(_staff_failure_deliveries(
                machine, reason, texts, resolution_entries, membership, message_kind))
    return deliveries


def main(arguments: list[str]) -> int:
    started = time.monotonic()
    pairs: list[tuple[str, str]] = []
    sender = ""
    scope: roster.RosterScope = roster.AllMachines()
    message_kind = SessionMessageKind.ORDINARY
    production_pending = False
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
    if not sender or not any(flag in FLAGS for flag, _ in pairs) or production_pending:
        print(USAGE, file=sys.stderr)
        return 2
    if os.environ.get("BROADCAST_RECOVER_PROOF") == "1" and (saved_id := os.environ.get("BROADCAST_DELIVERY_ID")):
        proof = _read_peer_proof(saved_id)
        if proof is None:
            return 1
        try:
            dispositions = cast(list[str], json.loads(_peer_proof_path(saved_id).with_suffix(".results.json").read_text()))
        except (OSError, ValueError):
            dispositions = [f"{name} - legacy delivery outcome is unknown" for name in proof.legacy]
        print(json.dumps({"id": saved_id, "dispositions": dispositions}))
        return 0
    identity = roster.sender_identity(os.environ)
    production_scope = any(flag in ("--production", "--resolved-production") for flag, _ in pairs)
    membership = _broadcast_membership(production_scope or any(flag == "--producers" for flag, _ in pairs))
    staff_failures: dict[str, str] = {}
    if production_scope or any(flag == "--of" for flag, _ in pairs):
        result = _read_roster(scope, membership)
        if production_scope and result.problems and all(
            isinstance(problem, roster.UnreadableSessionRecordProblem) for problem in result.problems
        ):
            time.sleep(sessions.retry_policy().registry_delay_seconds)
            result = _read_roster(scope, membership)
        for problem in result.diagnostics:
            print(f"broadcast: roster: {problem}", file=sys.stderr)
        host = roster.remote.other_machine()
        failures: list[str] = []
        for problem in result.problems:
            if production_scope and problem.startswith(STAFF_PROBLEM):
                _ = staff_failures.setdefault(roster.machine_name(), problem)
            elif production_scope and problem.startswith(f"{host}: {STAFF_PROBLEM}"):
                _ = staff_failures.setdefault(host, problem.removeprefix(f"{host}: "))
            elif production_scope or problem.startswith(f"{host}: not reached:"):
                failures.append(problem)
        if any(flag == "--of" for flag, _ in pairs):
            failures.extend(staff_failures.values())
        if failures:
            # Other roster problems prevent proof of group membership.
            failed = [_producer_failure(membership)] if isinstance(membership, staff.StaffUnreadable) else []
            if not failed or not production_scope:
                failed.append(Delivery(PeerOutput(host, f"NOT sent: {failures[0]}"), "NOT sent", ""))
            _ = report(failed)
            return 1
        if production_scope and isinstance(scope, roster.ThisMachine) and isinstance(membership, staff.StaffSnapshot):
            if initiator_failure := os.environ.get("BROADCAST_INITIATOR_STAFF_FAILURE"):
                staff_failures[host] = initiator_failure
        unit_entries = result.entries
        entries = [entry for entry in unit_entries if entry.machine == roster.machine_name()]
    else:
        entries = recipients(membership)
        unit_entries = entries
    texts: dict[BroadcastGroup, str] = {}
    workers: Workers | WorkersOfUnit = Workers()
    units: UnitDirectors | UnitsOfProduction | ProductionTargetOnPeer = UnitDirectors()
    scope_pending = False
    production_pending = False
    try:
        for flag, text in pairs:
            if flag in ("--of", "--resolved-unit"):
                workers = (_unit_group(text, unit_entries) if flag == "--of"
                           else WorkersOfUnit(*cast(tuple[str, str, str, str], json.loads(text))))
                scope_pending = True
                continue
            if flag in ("--production", "--resolved-production"):
                if flag == "--resolved-production":
                    units = UnitsOfProduction(*cast(tuple[str, str], json.loads(text)))
                elif isinstance(membership, staff.StaffUnreadable) and isinstance(scope, roster.AllMachines):
                    units = ProductionTargetOnPeer(text)
                elif staff_failures:
                    units = _production_with_missing_staff(text, unit_entries, membership)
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
        if staff_failures:
            _ = report([_machine_not_sent(machine, reason, message_kind)
                        for machine, reason in staff_failures.items()])
            return 1
        return 2
    supplied_id = os.environ.get("BROADCAST_DELIVERY_ID")
    peer = bool(os.environ.get("BROADCAST_CLOSING_MACHINES"))
    retry_only = bool(supplied_id) and (not peer or os.environ.get("BROADCAST_RETRY_ONLY") == "1")
    delivery_id = supplied_id or uuid4().hex
    deliveries = _orchestrate(sender, texts, entries, identity, scope, membership, message_kind, delivery_id,
                              retry_only=retry_only, resolution_entries=unit_entries,
                              staff_failures=staff_failures)
    every = report(deliveries)
    if not every and (retry_id := _retry_delivery_id(deliveries)):
        if peer:
            print(PEER_RETRY_PROOF + retry_id, file=sys.stderr)
        else:
            proof = ("BROADCAST_REQUIRE_PROOF=1",) if any(isinstance(delivery.recipient, PeerOutput)
                                                         and delivery.recipient.recovered_proof for delivery in deliveries) else ()
            command = ["env", f"BROADCAST_DELIVERY_ID={retry_id}", *proof, str(session_send.PYTHON_LAUNCHER),
                       str(Path(__file__).resolve()), *arguments]
            print(RETRY_LINE + shlex.join(command))
    sent = sum(delivery.outcome == "sent" for delivery in deliveries)
    kept = sum(delivery.outcome == "kept" for delivery in deliveries)
    saved = f", {kept} kept for later delivery" if kept else ""
    print(f"{sent} sent{saved} in {time.monotonic() - started:.0f} s")
    print(ending(texts, scope))
    return 0 if every else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
