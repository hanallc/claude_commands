"""Take the refill selection from `cargo style next` and apply its reply with the Python ledger writers.

Python stays the only ledger writer until S8. The reply names each write as an ordered effect, and this module
applies the effects only when the state that the reply observed is still the live state.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager, redirect_stdout
from contextvars import ContextVar
from dataclasses import dataclass
from typing import cast
from pathlib import Path

from scripts.lib import berth_board
from scripts.production.issues import Issue, frontmatter
from scripts.style import rules, style_ledger, style_proposals, style_stage_times
from scripts.style.unit_plans import PilotCrates, PilotScope
from scripts.style.style_reader import json_integer, json_list, json_object, json_text, reader_binary

STATE_SCHEMA = 1
next_stage_times: ContextVar[style_stage_times.AdapterStageTimes | None] = ContextVar("next_stage_times", default=None)


@contextmanager
def record_next_phase(main_started: float) -> Generator[None]:
    """Write one adapter report if this next-phase process used Rust."""
    directory = os.environ.get(style_stage_times.STAGE_DIRECTORY)
    if not directory:
        yield
        return
    times = style_stage_times.AdapterStageTimes(Path(directory), style_stage_times.process_start(main_started), main_started)
    token = next_stage_times.set(times)
    try:
        yield
    finally:
        next_stage_times.reset(token)
        if times.measured:
            try:
                times.write()
            except OSError as error:
                print(f"adapter stage times: {error}", file=sys.stderr)


class StaleSelection(style_ledger.LedgerError):
    """The live state differs from the state that the reply observed, so no effect is applied."""


@dataclass(frozen=True)
class UnitIdentity:
    staff_id: str
    name: str
    branch: str


@dataclass(frozen=True)
class BoardNotRead:
    """The first selection can finish before it needs the board."""

    def required_by(self, reply: Mapping[str, object]) -> bool:
        if reply["status"] != "unavailable":
            return False
        prerequisite = json_object(reply["prerequisite"])
        return prerequisite["kind"] == "board" and prerequisite["reason"] == _BOARD_NOT_READ_REASON


_BOARD_NOT_READ_REASON = "the adapter has not read the reservation board"
type SelectionBoard = berth_board.Board | berth_board.BoardUnavailable | BoardNotRead


@dataclass(frozen=True)
class SelectionState:
    """The production inputs that `cargo style next` and `cargo style queue` read from the state file."""

    unit: UnitIdentity
    branch_point: str
    families: tuple[rules.Family, ...]
    first_files: frozenset[str]
    family_pilot_scopes: Mapping[rules.Family, PilotScope]
    board: SelectionBoard
    unit_file_holders: Mapping[str, frozenset[str]]
    open_tickets: int
    worktree: Path
    pending_sync: str | None
    proposals_folder: Path | None
    production_id: str
    mechanical_rules: frozenset[str]

    def value(self) -> dict[str, object]:
        state: dict[str, object] = {
            "schema": STATE_SCHEMA,
            "unit": {"staff_id": self.unit.staff_id, "name": self.unit.name, "branch": self.unit.branch},
            "branch_point": self.branch_point,
            "families": list(self.families),
            "first_files": sorted(self.first_files),
            "family_pilot_scopes": {family: _scope_value(scope) for family, scope in self.family_pilot_scopes.items()},
            "board": _board_value(self.board),
            "unit_file_holders": {holder: sorted(paths) for holder, paths in self.unit_file_holders.items()},
            "open_tickets": self.open_tickets,
            "worktree": str(self.worktree),
            "production_id": self.production_id,
            "mechanical_rules": sorted(self.mechanical_rules),
        }
        if self.pending_sync is not None:
            state["pending_sync"] = self.pending_sync
        if self.proposals_folder is not None:
            state["proposals_folder"] = str(self.proposals_folder)
        return state


def _scope_value(scope: PilotScope) -> dict[str, object]:
    if isinstance(scope, PilotCrates):
        return {"kind": "crates", "crates": sorted(scope.members)}
    return {"kind": "all_crates"}


def _board_value(board: SelectionBoard) -> dict[str, object]:
    if isinstance(board, BoardNotRead):
        return {"status": "unavailable", "reason": _BOARD_NOT_READ_REASON}
    if isinstance(board, berth_board.BoardUnavailable):
        return {"status": "unavailable", "reason": board.reason}
    return {"status": "available", "reservations": [
        {"scopes": reservation.scopes, "edit_blocking_status": reservation.edit_blocking_status}
        for reservation in board.reservations()
    ]}


@dataclass(frozen=True)
class NoLedgerRevision:
    """The ledger schema does not store a revision."""


@dataclass(frozen=True)
class PresentLedgerRevision:
    value: int


LedgerRevision = NoLedgerRevision | PresentLedgerRevision


@dataclass(frozen=True)
class Observation:
    """The live state that one reply was computed from. `None` is a tip that did not resolve."""

    main_tip: str | None
    synced_tip: str | None
    unit_tip: str | None
    rule_pins: Mapping[str, str]
    ledger_revision: LedgerRevision


def _tip(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _revision_number(value: object) -> PresentLedgerRevision:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value < 2**64:
        raise style_ledger.LedgerError("ledger_revision: expected an unsigned 64-bit integer")
    return PresentLedgerRevision(value)


def _revision(value: object) -> LedgerRevision:
    if value == "absent":
        return NoLedgerRevision()
    if isinstance(value, int):
        return _revision_number(value)
    fields = json_object(value)
    if fields.keys() != {"revision"}:
        raise style_ledger.LedgerError("ledger_revision: expected a revision field")
    return _revision_number(fields["revision"])


def observation(value: object) -> Observation:
    fields = json_object(value)
    pins = json_object(fields["rule_pins"])
    return Observation(_tip(fields["main_tip"]), _tip(fields["synced_tip"]), _tip(fields["unit_tip"]),
                       {rule: json_text(blob) for rule, blob in pins.items()}, _revision(fields["ledger_revision"]))


def live_observation(repo: Path, ledger: style_ledger.Ledger, branch_point: str, unit_branch: str) -> Observation:
    """Read the state that a reply must still match before its effects are written."""
    try:
        main: str | None = style_ledger.pushed_branch_point_tip(repo, branch_point)
    except style_ledger.LedgerError:
        main = None
    try:
        synced: str | None = ledger.synced_commit()
    except style_ledger.LedgerError:
        synced = None
    unit = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{unit_branch}^{{commit}}"],
                          capture_output=True, text=True, check=False)
    pins = {rule.rule_id: rule.blob for rule in rules.load_rules(repo)}
    revision = ledger.selection_revision()
    return Observation(main, synced, unit.stdout.strip() if unit.returncode == 0 else None,
                       pins, NoLedgerRevision() if revision is None else _revision_number(revision))


def check_current(observed: Observation, live: Observation) -> None:
    """Refuse the write when any observed field moved after the reply was computed."""
    for name, before, after in (("main tip", observed.main_tip, live.main_tip),
                                ("synced tip", observed.synced_tip, live.synced_tip),
                                ("unit tip", observed.unit_tip, live.unit_tip),
                                ("rule pins", dict(observed.rule_pins), dict(live.rule_pins)),
                                ("ledger revision", observed.ledger_revision, live.ledger_revision)):
        if before != after:
            raise StaleSelection(f"stale selection: the {name} changed after cargo style read it")


def run_cargo_style(command: str, repo: Path, ledger: Path, unit: str, state: SelectionState,
                    binary: Path | None = None) -> dict[str, object]:
    """Run one `cargo style` selection command and return its reply object."""
    with tempfile.TemporaryDirectory(prefix="style-selection-") as folder:
        path = Path(folder) / "state.json"
        _ = path.write_text(json.dumps(state.value()), encoding="utf-8")
        arguments = [str(binary or reader_binary()), command, "--repo", str(repo), "--ledger", str(ledger),
                     "--unit", unit, "--state", str(path)]
        times = next_stage_times.get() if command == "next" else None
        if times is None:
            result = subprocess.run(arguments, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
        else:
            result = times.call("cargo_style", subprocess.run, arguments, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, check=False)
    # Exit 4 is the typed unavailable board reply; it still carries a reply object.
    if result.returncode not in (0, 4):
        detail = result.stderr.strip().splitlines()
        raise style_ledger.LedgerError(detail[-1] if detail else f"cargo style {command} exited {result.returncode}")
    lines = result.stdout.splitlines()
    if len(lines) != 1:
        raise style_ledger.LedgerError(f"cargo style {command} printed {len(lines)} reply lines, not 1")
    loaded = cast(object, json.loads(lines[0]))
    reply = json_object(loaded)
    if json_integer(reply["schema"]) != STATE_SCHEMA:
        raise style_ledger.LedgerError(f"cargo style {command} replied with schema {reply['schema']}")
    return reply


def reply_list(reply: Mapping[str, object], key: str) -> Sequence[dict[str, object]]:
    return [json_object(item) for item in json_list(reply.get(key, []))]


@dataclass(frozen=True)
class EffectContext:
    """What the effects write to besides the ledger."""

    ledger: style_ledger.Ledger
    worktree: Path


def _texts(value: object) -> tuple[str, ...]:
    return tuple(json_text(item) for item in json_list(value))


def _sites(value: object) -> list[dict[str, object]]:
    return [json_object(item) for item in json_list(value)]


def _cells(value: object) -> tuple[tuple[str, str], ...]:
    pairs = (_texts(item) for item in json_list(value))
    return tuple((rule, path) for rule, path in pairs)


def reply_family(text: str) -> rules.Family:
    """The style family that a reply names."""
    match text:
        case "names" | "values" | "types" | "modules":
            return text
        case _:
            raise style_ledger.LedgerError(f"cargo style replied with an unknown family {text!r}")


def _ticket_kind(text: str) -> style_ledger.TicketKind:
    match text:
        case "read" | "listed" | "structure" | "proposal":
            return text
        case _:
            raise style_ledger.LedgerError(f"cargo style next replied with an unknown ticket kind {text!r}")


def add_ticket(ledger: style_ledger.Ledger, row: Mapping[str, object]) -> None:
    """Insert the ticket row of a `ticket_add` effect; its rule blobs must be the ones the ledger pins now."""
    identity = json_text(row["id"])
    proposal = json_text(row.get("proposal", ""))
    ledger.ticket_add(identity, json_text(row["unit"]), _ticket_kind(json_text(row["kind"])),
                      json_text(row["family"]), json_text(row["crate"]), list(_texts(row["files"])),
                      list(_texts(row["rules"])), json_text(row["rule"]), _sites(row["sites"]) or None,
                      proposal, _cells(row["cells"]), _texts(row.get("finding_ids", [])),
                      proposals=tuple(Path(path) for path in _texts(row.get("proposals", []))))
    expected = {rule: json_text(blob) for rule, blob in json_object(row["rule_blobs"]).items()}
    pinned = {text.rule_id: text.blob for text in ledger.pinned_rule_texts(identity)}
    if pinned != expected:
        raise StaleSelection(f"stale selection: ticket {identity} pinned {pinned}, but cargo style read {expected}")


def apply_effect(context: EffectContext, effect: Mapping[str, object]) -> None:
    """Write one reply effect with the Python writer that the Python selection uses for it."""
    ledger = context.ledger
    pending = style_ledger.publication_path(context.worktree, "pending-sync")
    match json_text(effect["kind"]):
        case "advance_ticket_counter":
            value = json_integer(effect["value"])
            if (taken := ledger.next_ticket_id()) != str(value):
                raise StaleSelection(f"stale selection: the next ticket id is {taken}, but cargo style read {value}")
        case "ticket_drop":
            ticket = json_text(effect["ticket"])
            ledger.ticket_drop(ticket)
            print(f"dropped {ticket}: {json_text(effect['reason'])}")
        case "ticket_assign":
            ledger.ticket_assign(json_text(effect["ticket"]), json_text(effect["branch"]))
        case "ticket_add":
            add_ticket(ledger, json_object(effect["row"]))
        case "wait_for_sync":
            ledger.wait_for_sync(json_text(effect["unit"]))
        case "clear_sync_wait":
            ledger.clear_sync_wait(json_text(effect["unit"]))
        case "write_pending_sync":
            style_ledger.atomic_write(pending, (json_text(effect["target"]) + "\n").encode())
        case "delete_pending_sync":
            pending.unlink(missing_ok=True)
        case "follow_declarations":
            identities = _texts(effect["finding_ids"])
            tip = json_text(effect["tip"])
            reading = ledger.follow_declarations(identities, tip, style_proposals.approved_decision)
            followed = tuple(outcome.finding.finding_id for outcome in reading.outcomes)
            if reading.tip != tip or followed != identities:
                raise StaleSelection(f"stale selection: follow read {followed} at {reading.tip}, "
                                     + f"but cargo style read {identities} at {tip}")
        case "waive":
            _ = ledger.decline_findings(_texts(effect["finding_ids"]), json_text(effect["reason"]),
                                        style_ledger.WaiveByLedger())
        case "close":
            issue = Path(json_text(effect["issue"])).expanduser()
            style_proposals.proposal_command("close", str(issue), "--reason", json_text(effect["reason"]))
        case "refresh":
            issue = Path(json_text(effect["issue"]))
            writer = style_proposals.decision_writer(ledger, issue.parent, json_text(effect["parent"]))
            # As in the Python follow step, the notices of a refresh go to stderr.
            with redirect_stdout(sys.stderr):
                writer.refresh(Issue(issue, frontmatter(issue)))
        case "start":
            issue = Path(json_text(effect["issue"])).expanduser()
            style_proposals.proposal_command("start", str(issue))
        case "renumber":
            style_proposals.renumber()
        case kind:
            raise style_ledger.LedgerError(f"cargo style next replied with an unknown effect {kind!r}")


def apply_effects(context: EffectContext, effects: Sequence[Mapping[str, object]]) -> None:
    for effect in effects:
        with context.ledger.selection_effect():
            apply_effect(context, effect)
