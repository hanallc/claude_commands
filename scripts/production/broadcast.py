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
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, NamedTuple, cast

MESSAGE = Path(__file__).resolve().parent.parent / "message"
from scripts.message import roster  # noqa: E402
from scripts.lib import conf, names as display_names  # noqa: E402
from scripts.message import send_result, session_send, sessions
from scripts.message.review_hold import SessionMessageKind
from scripts.production import staff
from scripts.agents import worker_lifecycle

SEND = Path(os.environ.get("BROADCAST_SEND") or session_send.SEND_SCRIPT)
USAGE = ("usage: broadcast.py [--here] [--announcement] --from <your session> (--all TEXT | --producers TEXT | --showrunners TEXT | [--production SHOWRUNNER] --units TEXT"
         + " | --agents TEXT | [--of UNIT] --workers TEXT | --top-level TEXT)...")
# One relay peaked at 272 MB when measured (2026-10-07), so this many together hold about 6.5 GB.
AT_ONCE = 24
STUDIO_NOT_REACHED = "not reached; it gets the order at its next start"


def _studio_deadline() -> float:
    seconds = conf.read_or_repository("review_links", missing_keys_from_repository=True).whole("studio_order_seconds")
    if peer_limit := os.environ.get("BROADCAST_STUDIO_SECONDS"):
        seconds = min(seconds, float(peer_limit))
    return worker_lifecycle.effective_deadline(time.monotonic() + seconds)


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


def _send(session: str, sender: str, text: str, message_kind: SessionMessageKind, *options: str,
          deadline: float = math.inf) -> tuple[Outcome, str]:
    if message_kind is SessionMessageKind.USER_ANNOUNCEMENT:
        options = (*options, "--announcement")
    return _send_message(session, sender, text, *options, deadline=deadline)


def _send_message(session: str, sender: str, text: str, *options: str,
                  deadline: float = math.inf) -> tuple[Outcome, str]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return "not reached", "Delivery timed out."
    try:
        done = subprocess.run(session_send.send_argv("--to", session, "--from", sender, *options, "--text", text,
                                                    send_script=SEND),
                              capture_output=True, text=True, check=False,
                              timeout=remaining if math.isfinite(remaining) else None)
    except subprocess.TimeoutExpired:
        return "not reached", "Delivery timed out."
    result = send_result.send_outcome(done.returncode, done.stdout)
    announcement = "--announcement" in options
    studio_order = "--studio-order" in options
    if isinstance(result, send_result.ConfirmedSendOutcome):
        outcome = result.header.outcome
        detail = result.header.detail
        if studio_order and outcome == "skipped" and detail == "the earlier copy has durable acceptance":
            return "sent", ""
        if studio_order and outcome != "sent":
            return "not reached", " ".join(f"{outcome}: {detail}".split())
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
    *, studio_order: str = "", deadline: float = math.inf,
) -> list[Delivery]:
    if not texts:
        return []
    last = "" if studio_order else ending(texts, scope)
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
                if studio_order or announcement and (
                    isinstance(entry.session, roster.ClaudeSession) or not isinstance(entry.pane, roster.NoHerdrPane)
                ):
                    return Delivery(recipient, "not reached", " ".join(entry.reach.reason.split()))
                return Delivery(recipient, "no live session", _unreachable(entry, entry.reach))
            case roster.Messageable(address):
                try:
                    if studio_order:
                        native = _native_id(entry)
                        if not native:
                            return Delivery(recipient, "not reached", "The native session is unavailable.")
                        prefix = "codex:" if isinstance(entry.thread, roster.CodexThread) else "session:"
                        outcome, detail = _send(prefix + native, sender, text, message_kind,
                                                "--here", "--studio-order", studio_order, deadline=deadline)
                    else:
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


def studio_order_failures(key: str, text: str) -> list[str]:
    deadline = _studio_deadline()
    membership = staff.initial_snapshot()
    found = _read_roster(roster.ThisMachine(), membership)
    deliveries = _orchestrate("nate", {AllRoles(): text}, found.entries, roster.sender_identity(os.environ),
                              roster.ALL_MACHINES, membership, SessionMessageKind.USER_ANNOUNCEMENT,
                              studio_order=key, deadline=deadline)
    deliveries.extend(_unlisted_studio_members(membership, found.entries))
    failures = [f"Roster: {problem}" for problem in found.problems]
    for recipient, outcome, detail in deliveries:
        if outcome == "not reached":
            name = recipient.session if isinstance(recipient, Recipient) else recipient.host if isinstance(recipient, PeerOutput) else ""
            failures.append(f"{name} - {STUDIO_NOT_REACHED}. {detail}".rstrip())
    return failures


def _unlisted_studio_members(record: staff.StaffSnapshot, entries: Sequence[roster.RosterEntry]) -> list[Delivery]:
    observed = {_native_id(entry) for entry in entries}
    missing: list[Delivery] = []
    for row in record.rows:
        if not row.current_session or row.current_session in observed or isinstance(row.worktree, staff.RemovedWorktree):
            continue
        parent = record.parent_of(row) if row.kind == "worker" else None
        machine = staff.member_machine(row) or (staff.member_machine(parent) if parent is not None else "")
        if machine:
            alias = roster.remote.machine_alias(machine)
            if isinstance(alias, roster.remote.MachineAlias) and alias.alias == roster.remote.this_machine():
                missing.append(Delivery(Recipient(row.name, row.current_session), "not reached",
                                        "The session has no open route."))
    return missing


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


def _remote_arguments(sender: str, texts: Mapping[BroadcastGroup, str], message_kind: SessionMessageKind,
                      *, studio_order: str = "") -> list[str]:
    arguments = ["--here", "--from", sender]
    if message_kind is SessionMessageKind.USER_ANNOUNCEMENT:
        arguments.append("--announcement")
    if studio_order:
        arguments.extend(("--studio-order", studio_order))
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


def _remote_broadcast(sender: str, texts: Mapping[BroadcastGroup, str], message_kind: SessionMessageKind,
                      *, studio_order: str = "", deadline: float = math.inf) -> list[Delivery]:
    host = roster.remote.other_machine()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return [_machine_not_sent(host, "timed out", message_kind)]
    environment = ["env", "-u", "CODEX_THREAD_ID", "-u", "CLAUDE_CODE_SESSION_ID"]
    if studio_order and math.isfinite(remaining):
        settings = conf.read_or_repository("review_links", missing_keys_from_repository=True)
        reply = min(remaining / 2, settings.number("studio_order_reply_seconds"))
        environment.append(f"BROADCAST_STUDIO_SECONDS={remaining - reply}")
    if "BROADCAST_SEND" in os.environ:
        environment.append(f"BROADCAST_SEND={os.environ['BROADCAST_SEND']}")
    environment.append(
        f"BROADCAST_CLOSING_MACHINES={os.environ.get('BROADCAST_CLOSING_MACHINES') or roster.machine_name() + ' and ' + host}"
    )
    command = (shlex.join(environment)
               + ' "$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/production/broadcast.py" '
               + shlex.join(_remote_arguments(sender, texts, message_kind, studio_order=studio_order)))
    try:
        done = subprocess.run(["ssh", "-o", "BatchMode=yes", host, command],
                              capture_output=True, text=True, timeout=min(120, remaining), check=False)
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
        if studio_order and line.startswith("broadcast: roster: ") and not line.startswith("broadcast: roster: warning:"):
            deliveries.append(Delivery(PeerOutput(host, line), "not reached", line.removeprefix("broadcast: roster: ")))
        else:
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
    *, studio_order: str = "", deadline: float = math.inf,
) -> list[Delivery]:
    if not texts:
        return []
    here_texts = _machine_texts(texts, here=True)
    peer_texts = _machine_texts(texts, here=False)
    candidates = [
        entry for entry in entries
        if studio_order or ((entry.role != "worker" or isinstance(entry.reach, roster.Messageable))
                            and not roster.is_sender(entry, identity))
    ]
    deliveries: list[Delivery] = []
    producer_names: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        peer = (pool.submit(_remote_broadcast, sender, peer_texts, message_kind, studio_order=studio_order, deadline=deadline)
                if isinstance(scope, roster.AllMachines) and peer_texts else None)
        if isinstance(membership, staff.StaffUnreadable):
            if studio_order:
                deliveries.append(Delivery(Recipient("staff roster"), "not reached", str(membership)))
            else:
                deliveries.append(_producer_failure(membership))
                del here_texts[Producers()]
        elif membership is not None:
            producer_names = {row.current_session: row.name for row in membership.find(kind="producer")}
        deliveries.extend(_broadcast(sender, here_texts, candidates, scope, producer_names, message_kind,
                                     studio_order=studio_order, deadline=deadline))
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
    studio_order = ""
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
                "--of", "--production", "--resolved-production", "--from", "--studio-order"}:
            print(USAGE, file=sys.stderr)
            return 2
        value = arguments[index + 1]
        if flag == "--from":
            sender = value
        elif flag == "--studio-order":
            studio_order = value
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
    membership = _producer_membership(bool(studio_order) or any(flag == "--producers" for flag, _ in pairs))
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
    if studio_order and (sender != "nate" or list(texts) != [AllRoles()]
                         or message_kind is not SessionMessageKind.USER_ANNOUNCEMENT):
        print(USAGE, file=sys.stderr)
        return 2
    deadline = _studio_deadline() if studio_order else math.inf
    deliveries = _orchestrate(sender, texts, entries, identity, scope, membership, message_kind,
                              studio_order=studio_order, deadline=deadline)
    if studio_order and isinstance(membership, staff.StaffSnapshot):
        deliveries.extend(_unlisted_studio_members(membership, entries))
    every = report(deliveries)
    print(f"{sum(delivery.outcome == 'sent' for delivery in deliveries)} sent in {time.monotonic() - started:.0f} s")
    print(ending(texts, scope))
    return 0 if every else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
