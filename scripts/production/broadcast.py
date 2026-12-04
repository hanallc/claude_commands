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

import json
import math
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Collection, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, NamedTuple, cast

MESSAGE = Path(__file__).resolve().parent.parent / "message"
from scripts.message import roster  # noqa: E402
from scripts.lib import names as display_names  # noqa: E402
from scripts.message import send_result, session_send, sessions
from scripts.message.review_hold import SessionMessageKind
from scripts.production import staff

SEND = Path(os.environ.get("BROADCAST_SEND") or session_send.SEND_SCRIPT)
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


@dataclass(frozen=True)
class TopLevel:
    """Claude sessions that receive top-level announcements."""


BroadcastGroup = AllRoles | Producers | Showrunners | UnitDirectors | UnitsOfProduction | Agents | Workers | WorkersOfUnit | TopLevel
Outcome = Literal["sent", "kept", "held", "skipped", "no live session", "NOT sent", "not reached"]
SessionOutcome = Literal["sent", "forwarded", "kept", "skipped", "not reached", "not confirmed"]
NOT_REACHED_SUMMARY = "Sessions not reached - "
NOT_REACHED_STATUS = " - not reached: "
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

    def label(self) -> str:
        return f"{self.session} [{self.address}]" if self.address and self.address != self.session else self.session


@dataclass(frozen=True)
class PeerOutput:
    host: str
    line: str


@dataclass(frozen=True)
class GroupWithoutMembers:
    group: BroadcastGroup


class Delivery(NamedTuple):
    recipient: Recipient | PeerOutput | GroupWithoutMembers
    outcome: Outcome
    detail: str


class SessionDelivery(NamedTuple):
    session: str
    outcome: SessionOutcome
    detail: str = ""

    def line(self) -> str:
        if self.outcome == "forwarded":
            return f"{self.session} - sent to {self.detail}"
        return f"{self.session} - {self.outcome}" + (f": {self.detail}" if self.detail else "")


@dataclass(frozen=True)
class WorkerHolderDelivery:
    session: str
    holder_id: staff.StaffId
    outcome: Literal["forwarded"] = "forwarded"


BroadcastSessionDelivery = SessionDelivery | WorkerHolderDelivery


def decode_session_deliveries(value: object) -> tuple[SessionDelivery, ...]:
    if not isinstance(value, list):
        raise ValueError("The broadcast reply has no delivery list.")
    deliveries: list[SessionDelivery] = []
    for row in cast(list[object], value):
        match row:
            case {"session": str(session), "outcome": str(outcome), "detail": str(detail)} if outcome in (
                    "sent", "forwarded", "kept", "skipped", "not reached", "not confirmed"):
                deliveries.append(SessionDelivery(session, outcome, detail))
            case _:
                raise ValueError("The broadcast reply has an invalid delivery.")
    return tuple(deliveries)


def _producer_membership(requested: bool) -> staff.StaffSnapshot | staff.StaffUnreadable | None:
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
        return replace(peer, problems=[f"staff membership: {membership}", *peer.problems])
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


def selects(group: BroadcastGroup, entry: roster.RosterEntry, producer_sessions: Collection[str] = ()) -> bool:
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
            return (entry.role == "unit director" and isinstance(entry.showrunner, roster.UnderShowrunner)
                    and entry.showrunner.address == address)
        case Agents():
            return entry.role in ("worker", "freestanding")
        case Workers():
            return entry.role == "worker"
        case WorkersOfUnit(address):
            return (entry.role == "worker" and isinstance(entry.director, roster.UnderDirector)
                    and entry.director.address == address)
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


def _run_send(session: str, sender: str, text: str, *options: str,
              deadline: float = math.inf) -> subprocess.CompletedProcess[str]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Delivery timed out.")
    return subprocess.run(session_send.send_argv("--to", session, "--from", sender, *options, "--text", text, send_script=SEND),
                          capture_output=True, text=True, check=False,
                          timeout=remaining if math.isfinite(remaining) else None)


def _send_message(session: str, sender: str, text: str, *options: str) -> tuple[Outcome, str]:
    done = _run_send(session, sender, text, *options)
    result = send_result.send_outcome(done.returncode, done.stdout)
    announcement = "--announcement" in options
    if isinstance(result, send_result.ConfirmedSendOutcome):
        outcome = result.header.outcome
        detail = result.header.detail
        if outcome == "sent":
            return "sent", ""
        if outcome == "kept":
            address_prefix = f"{session} is "
            if detail.startswith(address_prefix):
                detail = detail.removeprefix(address_prefix).partition(";")[0]
            if announcement:
                return "not reached", " ".join(f"kept: {detail}".split())
            return "kept", detail
        if announcement:
            return "not reached", " ".join(f"{outcome}: {detail}".split())
        if outcome in ("skipped", "replaced"):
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


def _broadcast(
    sender: str, texts: Mapping[BroadcastGroup, str], entries: Sequence[roster.RosterEntry],
    scope: roster.RosterScope, producer_names: Mapping[str, str], message_kind: SessionMessageKind,
) -> list[Delivery]:
    if not texts:
        return []
    last = ending(texts, scope)
    announcement = message_kind is SessionMessageKind.USER_ANNOUNCEMENT
    chosen: list[tuple[roster.RosterEntry, str, bool]] = []
    producer_addresses: set[str] = set()
    for entry in entries:
        groups = [group for group in texts if selects(group, entry, producer_names)]
        if not groups:
            continue
        is_producer = Producers() in groups
        if is_producer and isinstance(entry.reach, roster.Messageable):
            if entry.reach.address in producer_addresses:
                continue
            producer_addresses.add(entry.reach.address)
        chosen.append((entry, texts[groups[-1]], is_producer))

    def deliver(chosen_entry: tuple[roster.RosterEntry, str, bool]) -> Delivery:
        entry, text, is_producer = chosen_entry
        shown = roster.shown_name(entry)
        recipient = Recipient(shown.render(), shown.address)
        match entry.reach:
            case roster.CannotReceiveMessages():
                if announcement and (
                    isinstance(entry.session, roster.ClaudeSession) or not isinstance(entry.pane, roster.NoHerdrPane)
                ):
                    return Delivery(recipient, "not reached", " ".join(entry.reach.reason.split()))
                return Delivery(recipient, "no live session", _unreachable(entry, entry.reach))
            case roster.Messageable(address):
                try:
                    outcome, detail = _send(address, sender, f"{text}\n\n{last}", message_kind, "--here")
                except OSError as error:
                    if announcement:
                        return Delivery(recipient, "not reached", " ".join(str(error).split()))
                    return Delivery(recipient, "NOT sent", str(error))
                if outcome == "kept" and is_producer:
                    return Delivery(Recipient(producer_names[_native_id(entry)], address), "held", detail)
                return Delivery(recipient, outcome, detail)

    with ThreadPoolExecutor(max_workers=AT_ONCE) as pool:
        return list(pool.map(deliver, chosen))


def broadcast(
    sender: str, texts: Mapping[BroadcastGroup, str], *, scope: roster.RosterScope = roster.ALL_MACHINES,
) -> list[Delivery]:
    """The same local and peer orchestration used by the command line."""
    identity = roster.sender_identity(os.environ)
    membership = _producer_membership(Producers() in texts)
    return _orchestrate(sender, texts, recipients(membership), identity, scope, membership, SessionMessageKind.ORDINARY)


def _session_delivery(recipient: Recipient, sender: str, text: str, route: tuple[str, ...],
                      deadline: float, *, address: str, message_key: str) -> BroadcastSessionDelivery:
    label = recipient.label()
    try:
        options = (*route, "--key", message_key) if message_key else route
        done = _run_send(address, sender, text, *options, "--report-recipient", deadline=deadline)
    except (TimeoutError, subprocess.TimeoutExpired):
        return SessionDelivery(label, "not confirmed", "Delivery timed out.")
    except OSError as error:
        return SessionDelivery(label, "not reached", str(error))
    result = send_result.send_outcome(done.returncode, done.stdout)
    if isinstance(result, send_result.ConfirmedSendOutcome):
        outcome, detail = result.header.outcome, " ".join(result.header.detail.split())
        if outcome == "sent":
            holders = [line.removeprefix("SEND_WORKER_HOLDER: ") for line in done.stderr.splitlines()
                       if line.startswith("SEND_WORKER_HOLDER: ")]
            if len(holders) == 1 and holders[0]:
                return WorkerHolderDelivery(label, staff.StaffId(holders[0]))
            return SessionDelivery(label, "sent")
        if outcome in ("queued", "kept"):
            return SessionDelivery(label, "kept", detail)
        if outcome == "skipped":
            return SessionDelivery(label, "skipped", detail)
        return SessionDelivery(label, "not reached", f"{outcome}: {detail}")
    detail = " ".join((done.stdout or done.stderr).split()) or f"exit {done.returncode}"
    return SessionDelivery(label, "not reached", detail)


def _announcement_staff(record: staff.StaffSnapshot) -> list[staff.StaffRow]:
    return [row for row in record.find()
            if not isinstance(row.exited, staff.Exited) and not isinstance(row.worktree, staff.RemovedWorktree)]


def _recipient_machine(row: staff.StaffRow, record: staff.StaffSnapshot) -> str:
    parent = record.parent_of(row) if row.kind == "worker" else None
    location = staff.member_machine(row) or (staff.member_machine(parent) if parent is not None else "")
    host = roster.remote.machine_alias(location) if location else None
    return host.alias if isinstance(host, roster.remote.MachineAlias) else ""


def unplaced_staff(record: staff.StaffSnapshot) -> frozenset[staff.StaffId]:
    return frozenset(row.id for row in _announcement_staff(record) if not _recipient_machine(row, record))


def _saved_recipients(membership: staff.StaffSnapshot) -> dict[str, dict[str, Recipient]]:
    targets: dict[str, dict[str, Recipient]] = {}
    for row in _announcement_staff(membership):
        if row.current_session:
            machine = _recipient_machine(row, membership)
            targets.setdefault(machine, {})[row.current_session] = Recipient(row.name, f"staff:{row.id}")
    return targets


def _peer_recipients(membership: staff.StaffSnapshot) -> roster.Roster:
    return roster.peer_roster(os.environ, roster.peer_authority(membership))


def broadcast_all(sender: str, text: str, membership: staff.StaffSnapshot, message_kind: SessionMessageKind,
                  *, deadline: float, queue_key: str = "", studio_order: bool = False) -> tuple[BroadcastSessionDelivery, ...]:
    """Send messages and report every known recipient within the time limit."""
    here, peer = roster.machine_name(), roster.remote.other_machine()
    saved = _saved_recipients(membership)
    saved_addresses = {native: recipient.address for targets in saved.values() for native, recipient in targets.items()}
    pending_order = membership.studio_announcement
    shared = (pending_order.recipients
              if studio_order and isinstance(pending_order, staff.PendingStudioAnnouncement) else frozenset[staff.StaffId]())
    shared_addresses = {f"staff:{identity}": identity for identity in shared}
    confirmed: set[staff.StaffId] = set()
    deliveries: list[BroadcastSessionDelivery] = []
    pool = ThreadPoolExecutor(max_workers=AT_ONCE)
    try:
        rosters = {pool.submit(_read_roster, roster.ThisMachine(), membership): here,
                   pool.submit(_peer_recipients, membership): peer}
        sends: dict[Future[BroadcastSessionDelivery], tuple[Recipient, str]] = {}

        def send_targets(machine: str, targets: dict[str, Recipient]) -> None:
            route = ("--here",) if machine == here else ("--machine", machine)
            if message_kind is SessionMessageKind.USER_ANNOUNCEMENT:
                route = (*route, "--announcement")
            if studio_order:
                route = (*route, "--studio-order")
            for native, recipient in targets.items():
                address = saved_addresses.get(native, recipient.address) if queue_key else recipient.address
                message_key = f"{queue_key}:{address}" if queue_key else ""
                sends[pool.submit(_session_delivery, recipient, sender, text, route, deadline,
                                  address=address, message_key=message_key)] = (recipient, address)

        while rosters or sends:
            pending = cast(list[Future[object]], [*rosters, *sends])
            ready, _ = wait(pending, timeout=max(0, deadline - time.monotonic()),
                            return_when=FIRST_COMPLETED)
            if not ready:
                break
            for reading in tuple(rosters.keys() & ready):
                machine = rosters.pop(reading)
                try:
                    found = reading.result()
                except (OSError, ValueError, staff.StaffRefused) as error:
                    found = roster.Roster([], [str(error)])
                deliveries.extend(SessionDelivery(f"{machine} roster", "not confirmed", problem) for problem in found.problems)
                targets = saved.pop(machine, {})
                for entry in found.entries:
                    shown = roster.shown_name(entry)
                    native = _native_id(entry)
                    unknown = saved.get("", {}).pop(native, None)
                    if isinstance(entry.reach, roster.Messageable):
                        targets[native or entry.reach.address] = Recipient(shown.render(), entry.reach.address)
                    elif unknown is not None:
                        if unknown.address in shared_addresses:
                            deliveries.append(SessionDelivery(unknown.label(), "kept", "In the staff startup copy."))
                        else:
                            targets[native] = unknown
                    elif native not in targets:
                        label = Recipient(shown.render(), shown.address).label()
                        deliveries.append(SessionDelivery(label, "not reached", entry.reach.reason))
                send_targets(machine, targets)
            if not rosters:
                unknown = saved.pop("", {})
                send_targets(here, {native: recipient for native, recipient in unknown.items()
                                    if recipient.address not in shared_addresses})
                deliveries.extend(SessionDelivery(recipient.label(), "kept", "In the staff startup copy.")
                                  for recipient in unknown.values() if recipient.address in shared_addresses)
            for sending in sends.keys() & ready:
                _, address = sends.pop(sending)
                delivery = sending.result()
                if isinstance(delivery, SessionDelivery) and delivery.outcome in ("sent", "skipped"):
                    if identity := shared_addresses.get(address):
                        confirmed.add(identity)
                deliveries.append(delivery)
        deliveries.extend(SessionDelivery(f"{machine} roster", "not confirmed", "Roster read timed out.")
                          for machine in rosters.values())
        deliveries.extend(SessionDelivery(recipient.label(), "kept", "In the staff startup copy.")
                          if recipient.address in shared_addresses else SessionDelivery(recipient.label(), "not confirmed")
                          for recipients in saved.values() for recipient in recipients.values())
        deliveries.extend(SessionDelivery(recipient.label(), "not confirmed") for recipient, _ in sends.values())
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if confirmed and isinstance(pending_order, staff.PendingStudioAnnouncement):
        staff.complete_studio_announcements(pending_order.key, frozenset(confirmed))
    return tuple(sorted(deliveries, key=lambda item: (item.session.casefold(), item.outcome)))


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
            case Recipient():
                label = recipient.label()
                print(f"{label} - {outcome}" + (f": {detail}" if detail else ""))
                if outcome == "not reached":
                    not_reached.append(f"{label} ({detail})")
    if not_reached:
        print(NOT_REACHED_SUMMARY + " | ".join(not_reached))
    return not not_reached and all(delivery.outcome != "NOT sent" for delivery in deliveries)


def _unit_group(target: str, entries: Sequence[roster.RosterEntry]) -> WorkersOfUnit:
    directors = [(entry, f"session:{entry.session.session_id}") for entry in entries
                 if entry.role == "unit director" and isinstance(entry.session, roster.ClaudeSession)]
    matches = [(entry, address) for entry, address in directors
               if entry.name == target or address == target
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
                         director.machine)


def _production_group(target: str, entries: Sequence[roster.RosterEntry]) -> UnitsOfProduction:
    showrunners = [(entry, f"session:{entry.session.session_id}") for entry in entries
                   if entry.role == "showrunner" and isinstance(entry.session, roster.ClaudeSession)]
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
        case UnitsOfProduction(production=production):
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
            or (group.machine == roster.machine_name()) == here}


def _remote_arguments(sender: str, texts: Mapping[BroadcastGroup, str], message_kind: SessionMessageKind) -> list[str]:
    arguments = ["--here", "--from", sender]
    if message_kind is SessionMessageKind.USER_ANNOUNCEMENT:
        arguments.append("--announcement")
    for group, text in texts.items():
        if isinstance(group, WorkersOfUnit):
            arguments.extend(("--of", group.address, "--workers", text))
        elif isinstance(group, UnitsOfProduction):
            arguments.extend(("--resolved-production", json.dumps([group.address, group.production]), "--units", text))
        elif isinstance(group, Workers):
            arguments.extend(("--all-workers", text))
        elif isinstance(group, UnitDirectors):
            arguments.extend(("--all-units", text))
        else:
            flag = next(flag for flag, candidate in FLAGS.items() if candidate == group)
            arguments.extend((flag, text))
    return arguments


def _peer_outcome(line: str) -> Outcome:
    for field in reversed(line.split(" - ")[1:]):
        status = field.partition(": ")[0]
        if status in {"sent", "kept", "held", "skipped", "NOT sent", "no live session"}:
            return cast(Outcome, status)
    return "no live session"


def _remote_broadcast(sender: str, texts: Mapping[BroadcastGroup, str], message_kind: SessionMessageKind) -> list[Delivery]:
    host = roster.remote.other_machine()
    environment = ["env", "-u", "CODEX_THREAD_ID", "-u", "CLAUDE_CODE_SESSION_ID"]
    if "BROADCAST_SEND" in os.environ:
        environment.append(f"BROADCAST_SEND={os.environ['BROADCAST_SEND']}")
    environment.append(
        f"BROADCAST_CLOSING_MACHINES={os.environ.get('BROADCAST_CLOSING_MACHINES') or roster.machine_name() + ' and ' + host}"
    )
    command = (shlex.join(environment)
               + ' "$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/production/broadcast.py" '
               + shlex.join(_remote_arguments(sender, texts, message_kind)))
    try:
        done = subprocess.run(["ssh", "-o", "BatchMode=yes", host, command],
                              capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        why = "timed out" if isinstance(error, subprocess.TimeoutExpired) else str(error).splitlines()[0]
        return [_machine_not_sent(host, why, message_kind)]
    if done.returncode == 255:
        why = (done.stderr or done.stdout or "not reached").strip().splitlines()[0]
        return [_machine_not_sent(host, why, message_kind)]
    deliveries: list[Delivery] = []
    for line in done.stdout.splitlines():
        if message_kind is SessionMessageKind.USER_ANNOUNCEMENT:
            if line.startswith(NOT_REACHED_SUMMARY):
                continue
            label, separator, reason = line.partition(NOT_REACHED_STATUS)
            if separator:
                deliveries.append(Delivery(Recipient(f"{host}: {label}"), "not reached", reason))
                continue
        deliveries.append(Delivery(PeerOutput(host, line), _peer_outcome(line), ""))
    for line in done.stderr.splitlines():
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


def _orchestrate(
    sender: str, texts: Mapping[BroadcastGroup, str], entries: Sequence[roster.RosterEntry],
    identity: roster.SenderIdentity, scope: roster.RosterScope,
    membership: staff.StaffSnapshot | staff.StaffUnreadable | None, message_kind: SessionMessageKind,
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
    producer_names: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        peer = (pool.submit(_remote_broadcast, sender, peer_texts, message_kind)
                if isinstance(scope, roster.AllMachines) and peer_texts else None)
        if isinstance(membership, staff.StaffUnreadable):
            deliveries.append(_producer_failure(membership))
            del here_texts[Producers()]
        elif membership is not None:
            producer_names = {row.current_session: row.name for row in membership.find(kind="producer")}
        deliveries.extend(_broadcast(sender, here_texts, candidates, scope, producer_names, message_kind))
        for group in here_texts:
            if not any(selects(group, entry, producer_names) for entry in candidates):
                deliveries.append(Delivery(GroupWithoutMembers(group), "no live session", ""))
        if peer is not None:
            deliveries.extend(peer.result())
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
        if index + 1 >= len(arguments) or flag not in FLAGS.keys() | {"--of", "--production", "--resolved-production", "--from"}:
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
    identity = roster.sender_identity(os.environ)
    membership = _producer_membership(any(flag == "--producers" for flag, _ in pairs))
    production_scope = any(flag in ("--production", "--resolved-production") for flag, _ in pairs)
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
        failures = (result.problems if production_scope else
                    [problem for problem in result.problems if problem.startswith(f"{host}: not reached:")])
        if failures:
            # Production delivery needs every row; unit name resolution needs a reachable peer.
            failed = [_producer_failure(membership)] if isinstance(membership, staff.StaffUnreadable) else []
            if not failed or not production_scope:
                failed.append(Delivery(PeerOutput(host, f"NOT sent: {failures[0]}"), "NOT sent", ""))
            _ = report(failed)
            return 1
        unit_entries = result.entries
        entries = [entry for entry in unit_entries if entry.machine == roster.machine_name()]
    else:
        entries = recipients(membership)
        unit_entries = entries
    texts: dict[BroadcastGroup, str] = {}
    workers: Workers | WorkersOfUnit = Workers()
    units: UnitDirectors | UnitsOfProduction = UnitDirectors()
    scope_pending = False
    production_pending = False
    try:
        for flag, text in pairs:
            if flag == "--of":
                workers = _unit_group(text, unit_entries)
                scope_pending = True
                continue
            if flag in ("--production", "--resolved-production"):
                units = (_production_group(text, unit_entries) if flag == "--production"
                         else UnitsOfProduction(*cast(tuple[str, str], json.loads(text))))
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
        return 2
    deliveries = _orchestrate(sender, texts, entries, identity, scope, membership, message_kind)
    every = report(deliveries)
    print(f"{sum(delivery.outcome == 'sent' for delivery in deliveries)} sent in {time.monotonic() - started:.0f} s")
    print(ending(texts, scope))
    return 0 if every else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
