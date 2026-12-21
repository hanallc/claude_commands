"""Show the account inventory without loading the lifecycle commands."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from threading import Thread
from typing import Literal, Never, TypedDict, cast, override

from scripts.production.development_roles import base_kind
from scripts.accounts import role_map
from scripts.agents import remote
from scripts.agents.inventory import CheckoutState, Host, InvalidInventory, Inventory, add_codex_roles, inventory, parse_inventory
from scripts.herdr import herdr
from scripts.herdr.herdr_types import HerdrFailure
from scripts.production import staff
from scripts.whoami import note_file
from scripts.whoami.account import Account, UnreadableAccount, named_claude_account, own_claude_account


class UnreachableMachine(TypedDict):
    machine: str
    unreachable: Literal[True]

class UnavailableMachine(TypedDict):
    machine: str
    status: Literal["unavailable"]
    rc: int
    reason: str

MachineStatusReport = Inventory | UnreachableMachine | UnavailableMachine


def _selected_account(requested: str | None) -> Account:
    if requested is None:
        return own_claude_account()
    parsed = note_file.parse_account_label(requested.casefold())
    if isinstance(parsed, note_file.NumberedAccountLabel) and parsed.tool == "codex":
        if sys.platform == "darwin":
            raise ValueError("Codex account labels are unavailable on this machine")
        for note in note_file.read_notes():
            if note.label == parsed.label and (login := note.get("login")):
                return Account("codex", login, note.label)
        raise ValueError(f"unknown account {requested}")
    return named_claude_account(requested)


def _host_text(host: Host) -> str:
    match host["kind"]:
        case "unit":
            return f"unit {host['unit']} (herdr {host['session_name']})"
        case "legacy tmux" | "legacy tmux unit":
            return f"{host['kind']} {host['session_name']} (manual recovery)"
        case "herdr":
            return f"herdr {host['herdr_session']}"
        case "ghostty" | "zed":
            desktop = host["desktop"]
            return (
                f"{host['kind']} on {desktop['name']}"
                if desktop["kind"] == "named"
                else host["kind"]
            )
        case kind:
            return kind

def _checkout_text(checkout: CheckoutState) -> str:
    if checkout["kind"] == "not a checkout":
        return "not a checkout"
    head = checkout["head"]
    name = head["name"] if head["kind"] == "branch" else head["commit"][:12]
    upstream = checkout["upstream"]
    tracking = (
        f"ahead {upstream['ahead']}"
        if upstream["kind"] == "tracking"
        else "no upstream"
    )
    return f"{name} {tracking}, {len(checkout['dirty'])} dirty"

def _inventory_lines(report: Inventory, kept_workers: Mapping[str, list[str]]) -> list[str]:
    lines = [f"{report['machine']}:"]
    for session in report["sessions"]:
        summary = f"  {session['kind']} {session['name']} · {_host_text(session['host'])}"
        summary += f" · {session['status']} · {_checkout_text(session['checkout'])}"
        if (account := session.get("codex_account")):
            summary += f" · {account}"
        if (workers := kept_workers.get(session["session_id"])) is not None:
            summary += " · paused (workers kept" + (f": {', '.join(workers)})" if workers else ")")
        lines.append(summary)
        lines.extend(f"    timer {timer}" for timer in session["timers"])
    lines.extend(
        f"  unknown account · {item['pid']} {item['name']} · {item['reason']}"
        for item in report["unattributed"]
    )
    if not report["sessions"] and not report["unattributed"]:
        lines.append(f"  no sessions on {report['label']}")
    return lines

def _unavailable(machine: str, rc: int, reason: str) -> UnavailableMachine:
    return {
        "machine": machine,
        "status": "unavailable",
        "rc": rc,
        "reason": reason.strip() or "remote command failed",
    }

def _local_inventory(selected: Account, include_codex: bool, homes_only: bool) -> tuple[Inventory, dict[str, list[str]]]:
    membership = staff.snapshot()
    with staff.supplied_snapshot(membership), herdr.observation_snapshot():
        if selected.tool == "codex":
            report = Inventory(machine=remote.local_machine(), login=selected.login, label=selected.label,
                               sessions=[], unattributed=[])
        else:
            report = inventory(selected.login)
        if include_codex or selected.tool == "codex":
            add_codex_roles(report, membership, homes_only=homes_only or sys.platform == "darwin",
                            label=selected.label if selected.tool == "codex" else "")
        live_ids = {session["session_id"] for session in report["sessions"]}
        directors = [row for row in membership.rows if row.current_session in live_ids
                     and base_kind(row.kind) in ("unit", "showrunner")
                     and isinstance(row.paused, staff.Paused) and row.paused.keep_workers]
        if not directors:
            return report, {}
        from scripts.herdr import worker_panes

        workers = worker_panes.observe_parents(directors, membership)
        return report, {str(row.current_session): sorted(state.row.name for state in workers[row.id]
                                                        if isinstance(state, worker_panes.OpenWorker))
                        for row in directors}


def _peer_status_fields(output: str, inventory_report: Inventory) -> dict[str, list[str]]:
    """Read the status fields after parse_inventory validates the report."""
    report = cast(dict[str, list[dict[str, object]]], json.loads(output))
    result: dict[str, list[str]] = {}
    for session, parsed in zip(report["sessions"], inventory_report["sessions"], strict=True):
        if isinstance(display := session.get("codex_account"), str):
            cast(dict[str, object], cast(object, parsed))["codex_account"] = display
        identity = cast(str, session["session_id"])
        workers = session.get("kept_workers")
        if isinstance(workers, list) and all(isinstance(name, str) for name in cast(list[object], workers)):
            result[identity] = cast(list[str], workers)
    return result


@dataclass(frozen=True)
class PeerStatusAuthority:
    membership: staff.StaffSnapshot
    accounts: role_map.RoleMap

    def encode(self) -> str:
        return json.dumps({
            "staff": self.membership.encode(),
            "role_map": role_map.encode_role_map(self.accounts, include_test=False),
        })


@dataclass(frozen=True)
class ReadStatusAuthority:
    """Read staff and roles from their authorities during status."""


def peer_status_authority() -> PeerStatusAuthority | ReadStatusAuthority:
    """Supply staff and roles from the production staff owner."""
    if not staff.provides_peer_authority():
        return ReadStatusAuthority()
    try:
        roles = role_map.read_role_map()
    except role_map.RoleMapUnavailable:
        return ReadStatusAuthority()
    return PeerStatusAuthority(staff.authority_snapshot(), roles)


def decode_peer_status_authority(text: str) -> PeerStatusAuthority | ReadStatusAuthority:
    """Decode the peer's staff and roles together."""
    try:
        value = cast(object, json.loads(text))
        if not isinstance(value, dict):
            return ReadStatusAuthority()
        document = cast(dict[str, object], value)
        membership, roles = document.get("staff"), document.get("role_map")
        if not isinstance(membership, str) or not isinstance(roles, str):
            return ReadStatusAuthority()
        accounts = role_map.decode_role_map_strict(roles)
        record = staff.decode_authority_snapshot(membership)
    except (OSError, ValueError, RecursionError):
        return ReadStatusAuthority()
    return PeerStatusAuthority(record, accounts)


@contextmanager
def status_authority(reading: PeerStatusAuthority | ReadStatusAuthority) -> Generator[None]:
    """Use the supplied staff and roles for this status command."""
    with ExitStack() as scope:
        if isinstance(reading, PeerStatusAuthority):
            _ = scope.enter_context(staff.supplied_snapshot(reading.membership))
            _ = scope.enter_context(role_map.supplied_role_map(reading.accounts))
        yield


def _status(selected: Account, here: bool, include_codex: bool, homes_only: bool) -> list[tuple[MachineStatusReport, dict[str, list[str]]]]:
    if here or selected.tool == "codex":
        reading: PeerStatusAuthority | ReadStatusAuthority = ReadStatusAuthority()
        stdin = sys.stdin
        if stdin is not None and os.environ.get(remote.STATUS_STAFF_STDIN) == "1" and not staff.is_owner():
            try:
                reading = decode_peer_status_authority(stdin.read())
            except (OSError, UnicodeError):
                pass
        with status_authority(reading):
            return [_local_inventory(selected, include_codex, homes_only)]

    arguments = ["status", selected.login, "--json", "--here"]
    if include_codex:
        arguments.append("--codex-homes")
    view = peer_status_authority()
    payload = view.encode() if isinstance(view, PeerStatusAuthority) else ""
    peer: Future[tuple[int, str]] = Future()
    cancellation = remote.RemoteCallCancellation()

    def read_peer() -> None:
        try:
            result = remote.run_remote(arguments, stdin=payload, cancellation=cancellation)
        except BaseException as error:
            peer.set_exception(error)
        else:
            peer.set_result(result)

    with status_authority(view):
        # A local failure must let the command exit before the peer replies.
        Thread(target=read_peer, daemon=True).start()
        try:
            local = _local_inventory(selected, include_codex, homes_only)
        except BaseException:
            cancellation.cancel()
            raise
        status, output = peer.result()

        machine = remote.other_machine()
        if status == 255:
            return [local, ({"machine": machine, "unreachable": True}, {})]
        if status != 0:
            return [local, (_unavailable(machine, status, output), {})]
        try:
            peer_report = parse_inventory(output)
        except InvalidInventory as error:
            return [local, (_unavailable(machine, status, str(error)), {})]
        return [local, (peer_report, _peer_status_fields(output, peer_report))]


def _report_json(report: MachineStatusReport, kept_workers: Mapping[str, list[str]]) -> Mapping[str, object]:
    if "sessions" not in report:
        return report
    sessions = [
        {**session, "kept_workers": workers}
        if (workers := kept_workers.get(session["session_id"])) is not None else session
        for session in report["sessions"]
    ]
    return {**report, "sessions": sessions}


class StatusArguments(argparse.Namespace):
    account: str | None = None
    as_json: bool = False
    here: bool = False
    codex_homes: bool = False


def add_arguments(command: argparse.ArgumentParser) -> None:
    _ = command.add_argument("account", nargs="?")
    _ = command.add_argument("--json", action="store_true", dest="as_json")
    _ = command.add_argument("--here", action="store_true")
    _ = command.add_argument("--codex-homes", action="store_true", help=argparse.SUPPRESS)


class _StatusUsageRequested(Exception):
    """The parser needs the full agents usage text."""


class _StatusArgumentParser(argparse.ArgumentParser):
    @override
    def error(self, message: str) -> Never:
        raise _StatusUsageRequested

    @override
    def print_help(self, file: object = None) -> Never:
        raise _StatusUsageRequested


def _parse_status(parser: argparse.ArgumentParser, arguments: list[str]) -> StatusArguments:
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    add_arguments(commands.add_parser("status"))
    return parser.parse_args(arguments, namespace=StatusArguments())


def main(arguments: list[str], *, usage: Callable[[], str]) -> int:
    try:
        options = _parse_status(_StatusArgumentParser(prog="agents"), arguments)
    except _StatusUsageRequested:
        parser = argparse.ArgumentParser(prog="agents", usage=usage().removeprefix("usage: ").rstrip())
        options = _parse_status(parser, arguments)
    try:
        selected = _selected_account(options.account)
        reports = _status(selected, options.here, options.account is None or options.codex_homes, options.codex_homes)
        if options.as_json:
            output = [_report_json(report, kept_workers) for report, kept_workers in reports]
            print(json.dumps(output[0] if options.here else output, sort_keys=True))
        else:
            print(f"{selected.label} · {selected.login}")
            for report, kept_workers in reports:
                if "sessions" in report:
                    print("\n".join(_inventory_lines(report, kept_workers)))
                elif "unreachable" in report:
                    print(f"{report['machine']}: unreachable")
                else:
                    print(f"{report['machine']}: unavailable (rc {report['rc']})")
        return 0
    except staff.StaffRefused as error:
        print(f"shutdown: StaffRefused: {error}", file=sys.stderr)
        return 2
    except (OSError, ValueError, staff.StaffNotFound, UnreadableAccount, HerdrFailure) as error:
        print(f"shutdown: {error}", file=sys.stderr)
        return 2
