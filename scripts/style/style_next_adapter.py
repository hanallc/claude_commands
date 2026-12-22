"""Take the refill selection from `cargo style next` and apply its reply with the Python ledger writers.

Python stays the only ledger writer until S8. The reply names each write as an ordered effect, and this module
applies the effects only when the state that the reply observed is still the live state.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
from collections.abc import Generator, Iterator, Mapping, Sequence
from contextlib import contextmanager, redirect_stdout
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import cache
from itertools import groupby
from typing import Literal, cast
from pathlib import Path

from scripts.lib import berth_board
from scripts.production import record_store
from scripts.production.issues import Issue, frontmatter
from scripts.production.proposal_issue import Refusal, require_generated_body
from scripts.style import declarations, rules, style_config, style_ledger, style_proposals, style_stage_times
from scripts.style.refill_findings import encode_proof
from scripts.style.style_reader import TicketWriter
from scripts.style.unit_plans import PilotCrates, PilotScope
from scripts.style.style_reader import ReaderError, json_integer, json_list, json_object, json_text, reader_binary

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


class RefillNeedsReselection(Exception):
    """The ledger skipped the selected ticket, so refill needs a new selection."""

    def __init__(self, ticket: str, refusal: style_ledger.RefusedReservation) -> None:
        super().__init__(f"skipped {ticket}: {refusal.reason}")
        self.ticket: str = ticket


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
    # Selection uses reservations as a set of blocked paths.
    reservations = sorted((tuple(sorted(item.scopes)), item.edit_blocking_status) for item in board.reservations())
    return {"status": "available", "reservations": [
        {"scopes": scopes, "edit_blocking_status": status} for scopes, status in reservations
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


@cache
def _selection_writer() -> TicketWriter:
    """Check selection values without a ledger or a reader process."""
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        return TicketWriter(connection)
    except BaseException:
        connection.close()
        raise


def _selection_check(action: str, *inputs: object) -> dict[str, object]:
    row = cast(tuple[str], _selection_writer().connection.execute(
        "SELECT style_ticket_write(?,?)", ("decide-follow-" + action, json.dumps(inputs))).fetchone())
    result = json_object(cast(object, json.loads(row[0])))
    if "refused" in result:
        raise style_ledger.LedgerError(json_text(result["refused"]))
    reply = json_object(result["result"])
    if "stale" in reply:
        raise StaleSelection("stale selection: " + json_text(reply["stale"]))
    return reply


def check_current(observed: Observation, live: Observation) -> None:
    if style_config.ticket_source() == style_config.ReaderSource.RUST:
        def fields(state: Observation) -> dict[str, object]:
            revision = state.ledger_revision
            return {"main tip": state.main_tip, "synced tip": state.synced_tip, "unit tip": state.unit_tip,
                    "rule pins": dict(state.rule_pins),
                    "ledger revision": revision.value if isinstance(revision, PresentLedgerRevision) else None}

        _ = _selection_check("current", fields(observed), fields(live))
        return
    """Refuse the write when any observed field moved after the reply was computed."""
    for name, before, after in (("main tip", observed.main_tip, live.main_tip),
                                ("synced tip", observed.synced_tip, live.synced_tip),
                                ("unit tip", observed.unit_tip, live.unit_tip),
                                ("rule pins", dict(observed.rule_pins), dict(live.rule_pins)),
                                ("ledger revision", observed.ledger_revision, live.ledger_revision)):
        if before != after:
            raise StaleSelection(f"stale selection: the {name} changed after cargo style read it")


DecisionSource = Literal["scan", "direct"]


@dataclass(frozen=True)
class DecisionInput:
    path: Path
    store: Path | None
    production: Path | None
    source: DecisionSource


def _absolute_path(path: Path) -> str:
    return "/" + os.path.abspath(path).lstrip("/")


class DecisionDigests:
    """Reuse a verified digest while the decision file keeps its stamp."""

    def __init__(self, database: Path) -> None:
        self.path: Path = database.with_name(database.name + ".decision-digests-v1.json")
        self.previous: dict[str, object] = {}
        self.checked: dict[str, object] = {}
        try:
            stored = cast(object, json.loads(self.path.read_text(encoding="utf-8")))
            if isinstance(stored, dict):
                self.previous = cast(dict[str, object], stored)
        except (OSError, ValueError):
            pass

    def matches(self, path: Path, absolute: str, expected: str) -> bool:
        before = record_store.file_stamp(path)
        regular = stat.S_ISREG(before[0])
        proof = [list(before), expected]
        if regular and self.previous.get(absolute) == proof and os.access(path, os.R_OK):
            self.checked[absolute] = proof
            return True
        if not _digest_matches(path, expected):
            return False
        if regular and record_store.file_stamp(path) == before:
            self.checked[absolute] = proof
        return True

    def save(self) -> None:
        if self.checked != self.previous:
            try:
                style_ledger.atomic_write(self.path, json.dumps(self.checked).encode())
            except OSError:
                pass


def _digest_matches(path: Path, expected: str) -> bool:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == expected


def decisions_match(value: object, inputs: Sequence[DecisionInput], *, digests: DecisionDigests | None = None) -> bool:
    """Compare the decision paths, owners, sources, and bytes with the Python inputs."""
    reported: dict[str, tuple[str | None, str | None, str, str]] = {}
    try:
        for item in json_list(value):
            fields = json_object(item)
            path = json_text(fields["path"])
            if path in reported:
                return False
            store = fields["store"]
            production = fields["production"]
            reported[path] = (None if store is None else json_text(store),
                              None if production is None else json_text(production),
                              json_text(fields["source"]), json_text(fields["sha256"]))
        expected = [(_absolute_path(item.path), item) for item in inputs]
        if reported.keys() != {path for path, _ in expected}:
            return False
        for path, item in expected:
            store, production, source, sha256 = reported[path]
            expected_store = None if item.store is None else _absolute_path(item.store)
            expected_production = None if item.production is None else _absolute_path(item.production)
            if (store, production, source) != (expected_store, expected_production, item.source):
                return False
            matches = (_digest_matches(item.path, sha256) if digests is None
                       else digests.matches(item.path, path, sha256))
            if not matches:
                return False
    except (KeyError, OSError, ReaderError):
        return False
    return True


def run_cargo_style(command: str, repo: Path, ledger: Path, unit: str, state: SelectionState,
                    binary: Path | None = None) -> dict[str, object]:
    """Return the selection reply from cargo style."""
    with tempfile.TemporaryDirectory(prefix="style-selection-") as folder:
        path = Path(folder) / "state.json"
        _ = path.write_text(json.dumps(state.value(), sort_keys=True), encoding="utf-8")
        arguments = [str(binary or reader_binary()), command, "--repo", str(repo), "--ledger", str(ledger),
                     "--unit", unit, "--state", str(path)]
        times = next_stage_times.get() if command == "next" else None
        if times is None:
            result = subprocess.run(arguments, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
        else:
            result = times.call("cargo_style", subprocess.run, arguments, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, check=False)
        return _selection_reply(command, result)


def _selection_reply(command: str, result: subprocess.CompletedProcess[str]) -> dict[str, object]:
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
    message = f"ticket {identity} pinned {pinned}, but cargo style read {expected}"
    if style_config.ticket_source() == style_config.ReaderSource.RUST:
        _ = _selection_check("pins", expected, pinned, message)
    elif pinned != expected:
        raise StaleSelection("stale selection: " + message)


def reply_declaration(value: object) -> declarations.Declaration:
    item = json_object(value)
    owner = json_object(item["owner"])
    scope: declarations.Owner
    match owner["kind"]:
        case "module_item":
            scope = declarations.ModuleItem()
        case "impl_or_trait_item":
            scope = declarations.ImplOrTraitItem(json_text(owner["name"]))
        case kind:
            raise style_ledger.LedgerError(f"cargo style next replied with an unknown declaration owner {kind!r}")
    return declarations.Declaration(json_text(item["keyword"]), json_text(item["name"]), scope)


def _follow_mutates_finding(claim: Mapping[str, object]) -> bool:
    match json_object(claim["declaration"])["status"]:
        case "declaration_moved" | "declaration_renamed" | "declaration_removed":
            return True
        case "finding_site":
            return json_object(claim["site_evidence"])["status"] == "unchanged"
        case ("declaration_not_read" | "declaration_in_place" | "declared_in_several_files" |
              "declared_in_another_crate" | "rename_awaiting_approval" | "declaration_gone_from_file" |
              "kept_for_open_build" | "trait_identity_uncertain" | "outside_rename_unresolved" |
              "statement_not_followed" | "approval_unobserved"):
            return False
        case status:
            raise style_ledger.LedgerError(f"cargo style next replied with an unknown follow outcome {status!r}")


def _follow_anchor(value: object) -> style_ledger.FindingAnchor:
    fields = json_object(value)
    if fields["status"] != "anchored":
        raise StaleSelection("stale selection: the follow outcome has no proved source anchor")
    return _source_anchor(fields)


def _source_anchor(fields: Mapping[str, object]) -> style_ledger.FindingAnchor:
    return style_ledger.FindingAnchor(json_text(fields["commit"]), json_text(fields["path"]),
                                      json_integer(fields["line"]))


def _follow_matches(claim: Mapping[str, object], outcome: style_ledger.DeclarationOutcome) -> bool:
    declaration = json_object(claim["declaration"])
    status = declaration["status"]
    match outcome:
        case style_ledger.DeclarationMoved() | style_ledger.DeclarationRenamed():
            if isinstance(outcome, style_ledger.DeclarationRenamed):
                if status != "declaration_renamed" or reply_declaration(declaration["renamed"]) != outcome.renamed:
                    return False
            elif status != "declaration_moved":
                return False
            return (reply_declaration(declaration["declaration"]) == outcome.declaration
                    and (json_text(declaration["path"]), json_integer(declaration["line"])) == (outcome.path, outcome.line))
        case style_ledger.DeclarationRemoved():
            if status != "declaration_removed":
                return False
            subject = declaration["declaration"]
            if isinstance(outcome.declaration, str):
                return subject == outcome.declaration
            return reply_declaration(subject) == outcome.declaration
        case style_ledger.FindingSite(evidence=style_ledger.UnchangedSite() as evidence):
            if status != "finding_site":
                return False
            site = json_object(claim["site_evidence"])
            target = json_object(site["site"])
            return ((json_text(target["path"]), json_integer(target["line"])) == (evidence.path, evidence.line)
                    and _source_anchor(json_object(site["anchor"])) == evidence.anchor)
        case _:
            return False


def _follow_claimed_mutations(ledger: style_ledger.Ledger, identities: tuple[str, ...], tip: str,
                              claims: Sequence[Mapping[str, object]]) -> None:
    rust = style_config.ticket_source() == style_config.ReaderSource.RUST
    if rust:
        selected = _selection_check("candidates", identities, tip, ledger.synced_commit(), claims)
        mutations = {identities[index]: claims[index] for index in map(json_integer, json_list(selected["mutations"]))}
    else:
        if (tuple(json_text(claim["finding_id"]) for claim in claims) != identities
                or len(set(identities)) != len(identities)):
            raise StaleSelection("stale selection: the follow outcomes do not match the candidate IDs")
        if ledger.synced_commit() != tip:
            raise StaleSelection(f"stale selection: the synced tip moved from {tip} before follow")
        mutations = {json_text(claim["finding_id"]): claim for claim in claims if _follow_mutates_finding(claim)}
    if not mutations:
        return

    def validate(reading: style_ledger.DeclarationReading) -> None:
        if rust:
            anchors = {outcome.finding.finding_id: {"commit": anchor.commit, "path": anchor.path, "line": anchor.line}
                       for outcome in reading.outcomes
                       if isinstance(anchor := ledger.finding_anchor(outcome.finding), style_ledger.FindingAnchor)}
            checked = _selection_check("proof", tip, tuple(mutations.values()), encode_proof(reading), anchors)
            for path in json_list(checked["issues"]):
                issue = Path(json_text(path))
                if style_proposals.open_decision(issue):
                    try:
                        require_generated_body(issue)
                        _ = style_proposals.decision_parent(issue)
                    except (style_ledger.LedgerError, Refusal) as error:
                        raise StaleSelection(f"stale selection: {error}") from error
            return
        if reading.tip != tip or tuple(outcome.finding.finding_id for outcome in reading.outcomes) != tuple(mutations):
            raise StaleSelection("stale selection: the ledger read different follow candidates or a different tip")
        for outcome in reading.outcomes:
            finding = outcome.finding
            identity = finding.finding_id
            claim = mutations[identity]
            file_removed = isinstance(outcome, style_ledger.DeclarationRemoved) and isinstance(outcome.declaration, str)
            if (not _follow_matches(claim, outcome)
                    or (not file_removed and ledger.finding_anchor(finding) != _follow_anchor(claim["anchor"]))):
                raise StaleSelection(f"stale selection: the follow proof for {identity} changed")
            if isinstance(finding.state, style_ledger.Filed) and not isinstance(outcome, style_ledger.DeclarationRenamed):
                issue = finding.state.proposal
                if style_proposals.open_decision(issue):
                    try:
                        require_generated_body(issue)
                        _ = style_proposals.decision_parent(issue)
                    except (style_ledger.LedgerError, Refusal) as error:
                        raise StaleSelection(f"stale selection: {error}") from error

    _ = ledger.follow_declarations(mutations, tip, style_proposals.approved_decision, validate=validate)


def _follow_declarations(ledger: style_ledger.Ledger, effect: Mapping[str, object]) -> None:
    identities = _texts(effect["finding_ids"])
    tip = json_text(effect["tip"])
    if "outcomes" in effect:
        _follow_claimed_mutations(ledger, identities, tip, reply_list(effect, "outcomes"))
        return
    rust = style_config.ticket_source() == style_config.ReaderSource.RUST
    current = ledger.synced_commit()
    if rust:
        _ = _selection_check("legacy", tip, current, [])
    elif current != tip:
        raise StaleSelection(f"stale selection: the synced tip moved from {tip} before follow")
    findings = {finding.finding_id: finding for finding in ledger.named_held(identities)}
    folders = (finding.state.proposal.parent for finding in findings.values()
               if isinstance(finding.state, style_ledger.Filed))
    if rust:
        selected = _selection_check("legacy", tip, current, list(map(str, folders)))["folder"]
        folder = None if selected is None else Path(json_text(selected))
    else:
        folder = next(folders, None)
    if folder is not None:
        writer = style_proposals.decision_writer(ledger, folder, "")
        with redirect_stdout(io.StringIO()):
            plan = style_proposals.run_follow(writer, (findings[identity] for identity in identities), dry_run=True)
        identities = tuple(outcome.finding.finding_id for outcome in plan.reading.outcomes)
    reading = ledger.follow_declarations(identities, tip, style_proposals.approved_decision)
    followed = tuple(outcome.finding.finding_id for outcome in reading.outcomes)
    message = f"follow read {followed} at {reading.tip}, but cargo style read {identities} at {tip}"
    if rust:
        _ = _selection_check("result", tip, reading.tip, identities, followed, message)
    elif reading.tip != tip or followed != identities:
        raise StaleSelection("stale selection: " + message)


def _refresh_decision(writer: style_proposals.DecisionWriter, effect: Mapping[str, object]) -> None:
    issue = Path(json_text(effect["issue"]))
    # Refresh notices go to stderr, as in the Python follow step.
    with redirect_stdout(sys.stderr):
        writer.refresh(Issue(issue, frontmatter(issue)))


def _refresh_folder(effect: Mapping[str, object]) -> Path | Literal["other_effect"]:
    return Path(json_text(effect["issue"])).parent if effect["kind"] == "refresh" else "other_effect"


def _refresh_group(context: EffectContext, folder: Path, effects: Iterator[Mapping[str, object]]) -> None:
    @cache
    def writer() -> style_proposals.DecisionWriter:
        return style_proposals.decision_writer(context.ledger, folder, "")

    for effect in effects:
        with context.ledger.selection_effect():
            _refresh_decision(replace(writer(), parent=json_text(effect["parent"])), effect)


def apply_effect(context: EffectContext, effect: Mapping[str, object]) -> None:
    """Write one reply effect with the Python writer that the Python selection uses for it."""
    ledger = context.ledger
    pending = style_ledger.publication_path(context.worktree, "pending-sync")
    match json_text(effect["kind"]):
        case "advance_ticket_counter":
            value = json_integer(effect["value"])
            taken = ledger.next_ticket_id()
            if style_config.ticket_source() == style_config.ReaderSource.RUST:
                _ = _selection_check("counter", value, taken)
            elif taken != str(value):
                raise StaleSelection(f"stale selection: the next ticket id is {taken}, but cargo style read {value}")
        case "ticket_drop":
            ticket = json_text(effect["ticket"])
            ledger.ticket_drop(ticket, queued_only=True)
            print(f"dropped {ticket}: {json_text(effect['reason'])}")
        case "ticket_assign":
            ticket = json_text(effect["ticket"])
            refusal = ledger.assign_refill_ticket(ticket, json_text(effect["branch"]))
            if refusal is not None:
                raise RefillNeedsReselection(ticket, refusal)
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
            _follow_declarations(ledger, effect)
        case "waive":
            _ = ledger.decline_findings(_texts(effect["finding_ids"]), json_text(effect["reason"]),
                                        style_ledger.WaiveByLedger())
        case "close":
            issue = Path(json_text(effect["issue"])).expanduser()
            style_proposals.proposal_command("close", str(issue), "--reason", json_text(effect["reason"]))
        case "refresh":
            issue = Path(json_text(effect["issue"]))
            writer = style_proposals.decision_writer(ledger, issue.parent, json_text(effect["parent"]))
            _refresh_decision(writer, effect)
        case "start":
            issue = Path(json_text(effect["issue"])).expanduser()
            style_proposals.proposal_command("start", str(issue))
        case "renumber":
            style_proposals.renumber()
        case kind:
            raise style_ledger.LedgerError(f"cargo style next replied with an unknown effect {kind!r}")


def apply_effects(context: EffectContext, effects: Sequence[Mapping[str, object]]) -> None:
    # Use fresh writer inputs after a different effect or a change of proposal folder.
    for folder, group in groupby(effects, _refresh_folder):
        if isinstance(folder, Path):
            _refresh_group(context, folder, group)
        else:
            for effect in group:
                refusal = None
                with context.ledger.selection_effect():
                    try:
                        apply_effect(context, effect)
                    except RefillNeedsReselection as error:
                        refusal = error
                # Release the savepoint before asking for another selection. Keep the ticket drop.
                if refusal is not None:
                    raise refusal
