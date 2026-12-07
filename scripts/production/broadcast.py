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
from scripts.lib import names as display_names  # noqa: E402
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


BroadcastGroup = AllRoles | Producers | Showrunners | UnitDirectors | UnitsOfProduction | Agents | Workers | WorkersOfUnit | TopLevel
Outcome = Literal["sent", "kept", "held", "skipped", "no live session", "NOT sent", "not reached"]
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
    delivery_id: str = ""


@dataclass(frozen=True)
class PeerOutput:
    host: str
    line: str
    delivery_id: str = ""


@dataclass(frozen=True)
class GroupWithoutMembers:
    group: BroadcastGroup


class Delivery(NamedTuple):
    recipient: Recipient | PeerOutput | GroupWithoutMembers
    outcome: Outcome
    detail: str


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
    done = subprocess.run(session_send.send_argv("--to", session, "--from", sender, *options, "--text", text, send_script=SEND),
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
            from scripts.message.send import is_once_accepted_skip
            if is_once_accepted_skip(detail):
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


def _broadcast(
    sender: str, texts: Mapping[BroadcastGroup, str], entries: Sequence[roster.RosterEntry],
    scope: roster.RosterScope, producer_names: Mapping[str, str], message_kind: SessionMessageKind, delivery_id: str,
    *, retry_only: bool = False,
) -> list[Delivery]:
    if not texts:
        return []
    last = ending(texts, scope)
    announcement = message_kind is SessionMessageKind.USER_ANNOUNCEMENT
    chosen: list[tuple[roster.RosterEntry, str, bool, str]] = []
    producer_addresses: set[str] = set()
    staff_recipients: set[str] = set()
    for entry in entries:
        recorded_test = _recorded_test_recipient(entry)
        if retry_only and not recorded_test:
            continue
        if entry.staff_address and not recorded_test:
            entry = replace(entry, staff_address="")
        groups = [group for group in texts if selects(group, entry, producer_names)]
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

    def deliver(chosen_entry: tuple[roster.RosterEntry, str, bool, str]) -> Delivery:
        entry, text, is_producer, receipt = chosen_entry
        shown = roster.shown_name(entry)
        recipient = Recipient(shown.render(), shown.address, delivery_id if receipt else "")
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
        return list(pool.map(deliver, chosen))


def broadcast(
    sender: str, texts: Mapping[BroadcastGroup, str], *, scope: roster.RosterScope = roster.ALL_MACHINES,
) -> list[Delivery]:
    """The same local and peer orchestration used by the command line."""
    identity = roster.sender_identity(os.environ)
    membership = _producer_membership(Producers() in texts)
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


def _remote_broadcast(sender: str, texts: Mapping[BroadcastGroup, str], message_kind: SessionMessageKind,
                      delivery_id: str, *, retry_only: bool = False) -> list[Delivery]:
    host = roster.remote.other_machine()
    environment = ["env", "-u", "CODEX_THREAD_ID", "-u", "CLAUDE_CODE_SESSION_ID"]
    if delivery_id:
        environment.append(f"BROADCAST_DELIVERY_ID={delivery_id}")
    if retry_only:
        environment.append("BROADCAST_RETRY_ONLY=1")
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
    peer_ids = [
        line.removeprefix(PEER_RETRY_PROOF) for line in done.stderr.splitlines() if line.startswith(PEER_RETRY_PROOF)
    ]
    peer_id = ""
    if len(peer_ids) == 1:
        candidate = peer_ids[0]
        if candidate == delivery_id or (not delivery_id and re.fullmatch(r"[0-9a-f]{32}", candidate)):
            peer_id = candidate
    for line in done.stdout.splitlines():
        if message_kind is SessionMessageKind.USER_ANNOUNCEMENT:
            if line.startswith(NOT_REACHED_SUMMARY):
                continue
            label, separator, reason = line.partition(NOT_REACHED_STATUS)
            if separator:
                deliveries.append(Delivery(Recipient(f"{host}: {label}", delivery_id=peer_id),
                                           "not reached", reason))
                continue
        deliveries.append(Delivery(PeerOutput(host, line, peer_id), _peer_outcome(line), ""))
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


def _orchestrate(
    sender: str, texts: Mapping[BroadcastGroup, str], entries: Sequence[roster.RosterEntry],
    identity: roster.SenderIdentity, scope: roster.RosterScope,
    membership: staff.StaffSnapshot | staff.StaffUnreadable | None, message_kind: SessionMessageKind, delivery_id: str,
    *, retry_only: bool = False,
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
    if isinstance(membership, staff.StaffSnapshot):
        producer_names = {row.current_session: row.name for row in membership.find(kind="producer")}
    with ThreadPoolExecutor(max_workers=2) as pool:
        peer = None
        if isinstance(scope, roster.AllMachines) and peer_texts:
            share_id = retry_only or any(
                _recorded_test_recipient(entry) and any(selects(group, entry, producer_names) for group in here_texts)
                for entry in candidates
            )
            peer = pool.submit(_remote_broadcast, sender, peer_texts, message_kind,
                               delivery_id if share_id else "", retry_only=retry_only)
        if isinstance(membership, staff.StaffUnreadable):
            deliveries.append(_producer_failure(membership))
            del here_texts[Producers()]
        deliveries.extend(_broadcast(sender, here_texts, candidates, scope, producer_names, message_kind, delivery_id,
                                     retry_only=retry_only))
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
            if flag in ("--of", "--resolved-unit"):
                workers = (_unit_group(text, unit_entries) if flag == "--of"
                           else WorkersOfUnit(*cast(tuple[str, str, str, str], json.loads(text))))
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
    supplied_id = os.environ.get("BROADCAST_DELIVERY_ID")
    peer = bool(os.environ.get("BROADCAST_CLOSING_MACHINES"))
    retry_only = bool(supplied_id) and (not peer or os.environ.get("BROADCAST_RETRY_ONLY") == "1")
    delivery_id = supplied_id or uuid4().hex
    deliveries = _orchestrate(sender, texts, entries, identity, scope, membership, message_kind, delivery_id,
                              retry_only=retry_only)
    every = report(deliveries)
    if not every and (retry_id := _retry_delivery_id(deliveries)):
        if peer:
            print(PEER_RETRY_PROOF + retry_id, file=sys.stderr)
        else:
            command = ["env", f"BROADCAST_DELIVERY_ID={retry_id}", str(session_send.PYTHON_LAUNCHER),
                       str(Path(__file__).resolve()), *arguments]
            print(RETRY_LINE + shlex.join(command))
    print(f"{sum(delivery.outcome == 'sent' for delivery in deliveries)} sent in {time.monotonic() - started:.0f} s")
    print(ending(texts, scope))
    return 0 if every else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
