#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Store style judgments and derive coverage at a repository's synced tip."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fcntl
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from collections import Counter, OrderedDict, defaultdict, deque
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager, nullcontext
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from enum import StrEnum
from functools import cached_property, lru_cache, wraps
from importlib import import_module
from itertools import batched, groupby
from pathlib import Path, PurePosixPath
from types import TracebackType
from typing import Concatenate, Literal, TypedDict, cast, overload

from scripts.lib import berth_board, conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.file_lock import exclusive
from scripts.lib.git_blob import git_blob_id
from scripts.lib.recorder_snapshot import OldRecorderState
from scripts.lib.user_zone import user_zone
from scripts.production import proposal_issue, staff, session_staff

from scripts.style.git_process import (CheckCouldNotRun as CheckCouldNotRun, GitReadFailed as GitReadFailed,
                         LedgerError as LedgerError, GitExitAnswers, SUCCESS_ONLY, run_git,
                         TreeEntry as TreeEntry, parse_tree_listing, blob_contents as blob_contents)

from scripts.style import _rule_request
from scripts.style import rules as rule_catalog
from scripts.style import style_footprint
from scripts.style import declarations
from scripts.style import finding_sites
from scripts.style.finding_sites import (FilingEligibleWithoutHistory as FilingEligibleWithoutHistory,
                           FindingAnchor as FindingAnchor, NeedsJudgment as NeedsJudgment,
                           SiteEvidence as SiteEvidence, UnchangedSite as UnchangedSite)
from scripts.style import style_item, style_rules
from scripts.style import style_config, style_finding
from scripts.style import style_reader
from scripts.style.live_proposals import ProposalFiles, ProposalReader, SavedApprovals, named_proposals
from scripts.style.style_reader import json_integer as number, json_list, json_object, json_text as text
from scripts.style import approved_renames
from scripts.style.approved_renames import (AppliedCheck, AppliedInCode, ApprovedRename, BindingProof, BindingRename, FileRename, Folder, MissingFile,
                              NoAppliedCheck, NoOuterBindingBlock, OuterBindingBlocked as OuterBindingBlocked, OuterBindingUnproved as OuterBindingUnproved, RenameNotApplied, applied_check,
                              approved_rename, binding_rename, binding_rename_check, binding_admission_check, file_rename)
from scripts.style.refill_inputs import RefillInputs, UnstoredFact, input_identity, regex_tool_identity
from scripts.style.refill_facts import RefillFacts, RefillWriteBatch, ImmediateRefillWrites
from scripts.style import refill_findings
from scripts.style.refill_findings import FindingFootprint, FindingResults, StoredFindingProof, encode_proof, decode_proof
from scripts.style.refill_cells import (CellState as CellState, CellDependencies, JudgmentCells,
                                       JUDGMENT_READER_VERSION, cell_identity)
from scripts.style.declarations import (BlockScopedImpl, Declaration, DeclaredFile, DeclaredItem, FileLevelImpl, ImplementedTrait, ImplOrTraitItem,
                          ImplPosition, UnprovedImplPosition,
                          NoImplementedTrait, TraitMembership, UnreadableImplementedTrait, moved_site_line, read_declarations)
from scripts.style.rules import Family, InputScope, MemberReach, Rule, Tier


@dataclass(frozen=True)
class BuildAdmissionAllowed:
    """The Rust admission proof permits the applied result to decide the build."""


@dataclass(frozen=True)
class BuiltEntryEvidence:
    """Separate edit/person-reading result and mandatory current local-admission capability."""

    applied: AppliedCheck
    admission: approved_renames.RenameAdmission | BuildAdmissionAllowed

    @property
    def outcome(self) -> AppliedCheck:
        if isinstance(self.admission, OuterBindingBlocked | OuterBindingUnproved):
            return self.admission
        return self.applied


@dataclass(frozen=True)
class _CheckedBuild(BuiltEntryEvidence):
    """Rust selected the outcome from the admission and the applied proof."""

    effect: object
    failures: tuple[FindingNotBuilt, ...]


# `removed` closes a ticket cell whose file the ticket's own commits deleted; it is not a verdict on code.
Verdict = Literal["clean", "fixed", "exception", "held", "waived", "removed"]
LintTool = Literal["clippy", "mend", "rustfmt"]
# Why a sync finished a tip: it ran the lint, or the tip holds the style branch's own tree, so no lint ran.
ProcessedTipReason = Literal["linted", "own hand-off"]
# How long every ledger connection waits for another writer's lock before it fails.
BUSY_TIMEOUT_SECONDS = 30
# Limit the source proofs held during a file step.
FOLLOW_BATCH_SIZE = 32
FOLLOW_SOURCE_FILES = 4
FOLLOW_ITEM_FILES = 128
FOLLOW_BODY_CHECKS = 4096
FOLLOW_BUILT_TREES = 4
# Beside the ledger: one line per membership=rust refill that compares the Rust and Python sites.
MEMBERSHIP_COMPARE = "membership_compare.log"
MEMBERSHIP_DIFFERENCES = "membership_compare_differences.log"
TICKET_NUMBER = re.compile(r"[1-9][0-9]*")
FINDING_REPLACEMENT_GUIDANCE = (
    "The After text replaces the whole Before span. Supply the full replacement, never the old wording with a new line added. "
    + "Rewrite a comment to name the constructs and keep every reason."
)


# The git objects that the catalog's synced cells read, from each cell's own `objects` list.
SYNCED_CELL_OBJECTS = (
    "SELECT DISTINCT o.value FROM refill_cells c, json_each(c.objects) o WHERE c.catalog=? AND c.view='synced'"
)

UNCOVERED_SUFFIX = "#uncovered"


def base_rule(rule: str) -> str:
    """Remove exactly one trailing uncovered-component suffix."""
    return rule.removesuffix(UNCOVERED_SUFFIX)


def base_rule_sql(reference: str) -> str:
    """The same key for a trusted SQL column reference or named bind parameter."""
    size = len(UNCOVERED_SUFFIX)
    return (f"CASE WHEN substr({reference},-{size})='{UNCOVERED_SUFFIX}' "
            + f"THEN substr({reference},1,length({reference})-{size}) ELSE {reference} END")


class DeclaredInputScope(StrEnum):
    RULE = "rule"
    FILE = "file"


@dataclass(frozen=True)
class UndeclaredInputScope:
    """The judge gave no input scope; a cell that allows file scope refuses a scoped verdict."""


UNDECLARED_INPUT_SCOPE = UndeclaredInputScope()
SCOPED_VERDICTS: tuple[Verdict, ...] = ("clean", "exception", "held")


class CellInputScope(StrEnum):
    FILE = "file"
    CRATE = "crate"
    MANIFEST = "manifest"
    MODULE = "module"


def _comparison_scope(declared: DeclaredInputScope, scope: CellInputScope) -> CellInputScope:
    return CellInputScope.FILE if declared == DeclaredInputScope.FILE else scope


def _cell_scope(rule: Rule, path: str, tip: RepositoryTip) -> CellInputScope:
    if (rule.tier == "D" and path.endswith(".rs") and path != tip.crate(path)
            and rule.input_scope != "manifest"):
        return CellInputScope.MODULE
    if rule.tier == "D" and rule.input_scope == "file" and path == tip.crate(path):
        return CellInputScope.CRATE
    return CellInputScope(rule.input_scope)


def _judgment_rule(component: Rule, path: str) -> Rule:
    """A listed rule's cell at a file that is not Rust takes the file's own inputs."""
    return replace(component, input_scope="file") if component.tier == "B" and not path.endswith(".rs") else component


WORKSPACE_BUILD_INPUTS = frozenset({
    "Cargo.toml", "Cargo.lock", ".cargo/config.toml", ".cargo/config", "rust-toolchain.toml", "rust-toolchain",
})


def protected_ticket_files(files: frozenset[str], crates: tuple[str, ...]) -> frozenset[str]:
    """A ticket's edit paths and the build inputs those paths depend on."""
    protected = {*WORKSPACE_BUILD_INPUTS, *files}
    for path in files:
        if path in WORKSPACE_BUILD_INPUTS:
            continue
        crate = next((crate for crate in crates if crate == "." or path == crate or path.startswith(crate + "/")), "")
        if not crate:
            if path.endswith(".rs"):
                raise LedgerError(f"unknown crate for {path}")
            continue
        if path == crate:
            raise LedgerError(f"directory footprint cannot be proved for {path}")
        protected.update(str(PurePosixPath(crate) / name) for name in ("Cargo.toml", "build.rs"))
    return frozenset(protected)


@dataclass(frozen=True)
class NoReadFiles:
    """The judgment uses its declared file or rule scope."""


NO_READ_FILES = NoReadFiles()


@dataclass(frozen=True)
class ReadFiles:
    """The judgment rests on its cell file and these named files."""

    paths: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.paths:
            raise LedgerError("--reads requires at least one file")


class ChangedBeforeLock(LedgerError):
    """Rows a writer read before its write lock changed before it took the lock."""


def retry_on_change[T](attempt: Callable[[], T], last: Callable[[], AbstractContextManager[None]] = nullcontext) -> T:
    """Run attempt again while the rows it read change before its write lock; the last change refuses.

    The last attempt runs inside last.
    """
    try:
        attempts = conf.read("style_ledger").whole("write.lock_attempts")
    except conf.Unusable as error:
        raise LedgerError(str(error)) from error
    for _ in range(attempts - 1):
        try:
            return attempt()
        except ChangedBeforeLock:
            continue
    with last():
        return attempt()


@dataclass(frozen=True)
class SyncWait:
    unit: str
    since: str
    token: str


@dataclass(frozen=True)
class Cell:
    rule: str
    path: str
    crate: str
    tier: Tier
    family: Family | None
    state: CellState


@dataclass(frozen=True)
class ListedSite:
    rule: str
    path: str
    crate: str
    line: int
    text: str


def _site_order(site: ListedSite) -> tuple[str, str, int, str]:
    return site.rule, site.path, site.line, site.text


def _site_line(site: ListedSite) -> str:
    return f"{site.rule} {site.path}:{site.line} {site.text!r}"


@dataclass(frozen=True)
class ListedSiteObservation:
    """Candidate inputs already checked by this ledger handle."""

    commit: str
    catalog: str
    pins: tuple[tuple[str, str], ...]
    regex_tool: str


@dataclass(frozen=True)
class UnobservedListedSites:
    """This ledger handle has not checked candidate inputs."""


@dataclass(frozen=True)
class RuleCounts:
    rule_id: str
    tier: Tier
    current: int
    stale: int
    open: int
    awaiting_merge: int
    held: int
    input_scope: InputScope
    _complete: bool | None = field(default=None, compare=False, repr=False)

    @property
    def total(self) -> int:
        return self.current + self.stale + self.open + self.awaiting_merge

    @property
    def complete(self) -> bool:
        if self._complete is not None:
            return self._complete
        return self.current == self.total


@dataclass(frozen=True)
class WholeRepository:
    """Coverage across every crate in the repository."""


@dataclass(frozen=True)
class CrateCoverage:
    crate: str


CoverageScope = WholeRepository | CrateCoverage
_WHOLE_REPOSITORY = WholeRepository()


def _finding_cell(definition: Rule, path: str, tip: RepositoryTip) -> str:
    """The judgment cell of a finding's site: its crate for a manifest structure rule, else its file."""
    return tip.crate(path) if definition.tier == "D" and definition.input_scope == "manifest" else path


def _crate_filter(scope: CoverageScope) -> str | None:
    return scope.crate if isinstance(scope, CrateCoverage) else None


FindingKind = Literal["rename", "type", "restructure"]
HeldStateName = Literal["unfiled", "filed", "waived", "built", "withdrawn"]
TicketKind = Literal["read", "listed", "structure", "proposal"]
TicketState = Literal["queued", "assigned", "checkpointed", "merged", "dropped"]
# A ticket in one of these states never changes again.
FINAL_TICKET_STATES: frozenset[TicketState] = frozenset({"merged", "dropped"})


@dataclass(frozen=True)
class NoIssuedTicket:
    """The unit has no issued ticket."""


@dataclass(frozen=True)
class Unfiled:
    """The finding has no proposal yet."""


@dataclass(frozen=True)
class Filed:
    proposal: Path


@dataclass(frozen=True)
class Waived:
    """The user has waived the finding."""


@dataclass(frozen=True)
class Built:
    """The approved finding has merged into the style branch. proposal is the decision that approved it."""

    proposal: Path


@dataclass(frozen=True)
class ExceptionVerdict:
    """A judgment under the rule's newer text found the finding's site an exception."""

    judgment_id: int


@dataclass(frozen=True)
class JudgedAgain:
    """A judgment under the rule's newer text, or another ticket's of a changed file under the same text, judged the
    finding's cell again and did not hold it; that judgment now decides the cell."""

    judgment_id: int


@dataclass(frozen=True)
class NotJudgedAgain:
    """No newer judgment at the finding's cell settles it."""


@dataclass(frozen=True)
class DuplicateOf:
    """Another finding holds this finding's change.

    A qualified rename can hold a bare rename. A whole test file move can hold its item moves.
    """

    finding_id: str


@dataclass(frozen=True)
class DeclarationGone:
    """The finding lost its declaration or file rename source at the synced tip."""

    commit: str


@dataclass(frozen=True)
class RuleBodyChanged:
    """The finding's rule now has this canonical body; ordinary refill must judge it again."""

    rule_blob: str


@dataclass(frozen=True)
class FoldUndone:
    """A whole test file move kept none of its item findings; `held unfold-test-files` returned them at this time."""

    at: str


WithdrawnBy = ExceptionVerdict | JudgedAgain | DuplicateOf | DeclarationGone | RuleBodyChanged | FoldUndone


def withdrawn_line(by: WithdrawnBy) -> str:
    match by:
        case ExceptionVerdict():
            return f"judgment {by.judgment_id} exception"
        case JudgedAgain():
            return f"judged again in judgment {by.judgment_id}"
        case DuplicateOf():
            return f"duplicate of {by.finding_id}"
        case DeclarationGone():
            return f"declaration gone at {by.commit[:7]}"
        case RuleBodyChanged():
            return f"rule body changed to {by.rule_blob[:8]}"
        case FoldUndone():
            return f"fold undone at {by.at}; its item findings returned"


@dataclass(frozen=True)
class NoDecision:
    """The finding was withdrawn while unfiled, before `file` put it in a decision."""


@dataclass(frozen=True)
class Withdrawn:
    """The finding left its decision, for the reason in by."""

    proposal: Path | NoDecision
    by: WithdrawnBy


HeldState = Unfiled | Filed | Waived | Built | Withdrawn


class WaiveProvenance(StrEnum):
    UNRECORDED = "unrecorded"
    UNIT = "unit"
    PERSON = "person"
    LEDGER = "ledger"


@dataclass(frozen=True)
class WaiveByUnit:
    ticket: str


@dataclass(frozen=True)
class WaiveByPerson:
    by: str


@dataclass(frozen=True)
class WaiveByLedger:
    """The ledger waived a finding whose file or site is gone."""


WaiveActor = WaiveByUnit | WaiveByPerson | WaiveByLedger
DeclineActor = WaiveByPerson | WaiveByLedger


def _waive_actor_record(actor: WaiveActor) -> tuple[WaiveProvenance, str]:
    match actor:
        case WaiveByUnit(ticket):
            if not ticket.strip():
                raise LedgerError("held waive --ticket requires a ticket")
            return WaiveProvenance.UNIT, ticket
        case WaiveByPerson(by):
            if not by.strip():
                raise LedgerError("held waive --person requires a name")
            return WaiveProvenance.PERSON, by
        case WaiveByLedger():
            return WaiveProvenance.LEDGER, "ledger"


@dataclass(frozen=True)
class NoRecordedWaiveActor:
    """An older waive has no caller name on the finding."""


def held_state_name(state: HeldState) -> HeldStateName:
    match state:
        case Unfiled():
            return "unfiled"
        case Filed():
            return "filed"
        case Waived():
            return "waived"
        case Built():
            return "built"
        case Withdrawn():
            return "withdrawn"


@dataclass(frozen=True)
class AllHeldFindings:
    """Findings in every state."""


@dataclass(frozen=True)
class HeldFindingsInState:
    state: HeldStateName


@dataclass(frozen=True)
class UnfiledFindingsFromOpenTickets:
    """Findings still subject to revision by an assigned or checkpointed ticket."""


@dataclass(frozen=True)
class ApprovedProposal:
    issue: Path
    unit: str
    finding_ids: tuple[str, ...]
    widened: tuple[str, ...] = ()
    base: str = ""
    other_issues: tuple[Path, ...] = ()

    @property
    def issues(self) -> tuple[Path, ...]:
        return (self.issue, *self.other_issues)


@dataclass(frozen=True)
class SelectedByCoverage:
    """The ticket requires the mechanical change filter against its saved base."""

    base: str


@dataclass(frozen=True)
class HeldJudgment:
    rule: str
    path: str
    commit: str
    ticket: str
    worker: str
    rule_blob: str


@dataclass(frozen=True)
class CellWaived:
    judgment: HeldJudgment


@dataclass(frozen=True)
class CellStillHeld:
    judgment: HeldJudgment


@dataclass(frozen=True)
class InputChangedSinceJudged:
    """The held judgment no longer describes the current input."""


@dataclass(frozen=True)
class NoHeldJudgment:
    """There is no held judgment for this finding's cell."""


@dataclass(frozen=True)
class UnknownRule:
    """The finding's rule is not in the catalog, so no judgment cell can be named for it."""


@dataclass(frozen=True)
class NewestHeldJudgment:
    """A cell's newest held judgment as a decline reads it, with the id of the cell's newest judgment of any verdict."""

    judgment_id: int
    judgment: HeldJudgment
    inputs: Judgment
    cell_newest_id: int


# What declining one finding did to the held judgment of its cell.
DeclineOutcome = CellWaived | CellStillHeld | InputChangedSinceJudged | NoHeldJudgment


@dataclass(frozen=True)
class NoBuildTicket:
    """No ticket holds this finding for a build."""


@dataclass(frozen=True)
class BuildTicket:
    ticket: str


# The id, state and checkpoint of a ticket that built or holds a finding.
LinkedTicket = tuple[str, TicketState, str]
# The checkpoint and base of the ticket that judged a finding; empty when there is no such ticket.
JudgingTicket = tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class FindingSourceHistory:
    """Original judgment and the commit preceding the last recorded follow."""

    anchor_commit: str
    previous_site_commit: str
    judging: JudgingTicket


def _refuse_open_ticket(finding_id: str, ticket: str, state: TicketState) -> None:
    if state not in FINAL_TICKET_STATES:
        raise LedgerError(f"{finding_id}: build ticket {ticket} still holds the finding")


@dataclass(frozen=True)
class BuiltAtMergeRows:
    """Every ledger row that decides whether a merge builds a finding, as read before the write lock."""

    finding: HeldFinding
    linked: tuple[LinkedTicket, ...]
    judging: JudgingTicket

    def refuse_open_build_ticket(self) -> None:
        """Refuse the finding while its build ticket, as read, is not merged or dropped."""
        if isinstance(self.finding.build_ticket, BuildTicket):
            ticket = self.finding.build_ticket.ticket
            states: dict[str, TicketState] = {id: state for id, state, _ in self.linked}
            if ticket not in states:
                raise LedgerError(f"unknown ticket {ticket}")
            _refuse_open_ticket(self.finding.finding_id, ticket, states[ticket])


@dataclass(frozen=True)
class NotReadByPerson:
    """No person read the code for the built finding; the applied check decides whether its change is in."""


@dataclass(frozen=True)
class ReadByPerson:
    """A person read the code for the built finding in place of the applied check, and reopen keeps that verdict.

    The state shows the verdict: filed again when the change is not in the code, built when it is. A new build
    clears it, because the person read the old build.
    """

    by: str


PersonReading = NotReadByPerson | ReadByPerson


def reading_line(state: HeldState, reading: ReadByPerson) -> str:
    match state:
        case Filed():
            verdict = "filed again by"
        case Built():
            verdict = "applied, read by"
        case _:
            verdict = "read by"
    return f"{verdict} {reading.by}: a person read the code"


@dataclass(frozen=True)
class NoWaiveUndo:
    """No person undid a waive of the finding: it was never waived, or its waive stands."""


@dataclass(frozen=True)
class WaiveUndoneBy:
    """A person undid the finding's waive, so it went back to unfiled.

    The record stays after every later change of the finding, a new waive included, so a later `file` never erases it.
    """

    by: str


WaiveUndo = NoWaiveUndo | WaiveUndoneBy
NO_WAIVE_UNDO = NoWaiveUndo()


@dataclass(frozen=True)
class NotFollowed:
    """The finding is at the path and line it was judged at."""


@dataclass(frozen=True)
class FollowedDeclaration:
    """The finding's declaration moved to another file, and the finding followed it at commit. The record is the last move."""

    from_path: str
    from_line: int
    commit: str


FollowState = NotFollowed | FollowedDeclaration


def followed_line(follow: FollowedDeclaration) -> str:
    return f"followed from {follow.from_path}:{follow.from_line} at {follow.commit[:7]}"


@dataclass(frozen=True)
class RuleCandidate:
    ticket: str
    unit: str
    path: str
    line: int
    idea: str
    created_at: str


@dataclass(frozen=True)
class HeldFinding:
    finding_id: str
    rule: str
    path: str
    line: int
    text: str
    kind: FindingKind
    before: str
    after: str
    rule_blob: str
    ticket: str
    state: HeldState
    build_ticket: NoBuildTicket | BuildTicket
    reading: PersonReading
    waive_undo: WaiveUndo
    follow: FollowState
    waive_provenance: WaiveProvenance
    waive_actor: WaiveActor | NoRecordedWaiveActor
    rename_disposition: OuterBindingBlocked | OuterBindingUnproved | NoOuterBindingBlock = NoOuterBindingBlock()


@dataclass(frozen=True)
class RefusedReservation:
    reason: str


def crate_extraction(finding: HeldFinding) -> bool:
    """Only the crate ownership rule can authorize a shared crate extraction."""
    return (finding.kind == "restructure"
            and base_rule(finding.rule) == "global:rust/behavior-lives-in-its-most-cohesive-crate.md")


def ticket_file_renames(findings: Iterable[HeldFinding]) -> dict[str, tuple[FileRename, ...]] | RefusedReservation:
    """Read each finding's moves and require unique source and destination paths across the ticket."""
    plans: dict[str, tuple[FileRename, ...]] = {}
    for finding in findings:
        if finding.kind != "rename":
            continue
        intent = approved_renames.classify_rename(finding.path, finding.before, finding.after)
        if isinstance(intent, approved_renames.UnparsedFileRenames):
            return RefusedReservation(f"{finding.finding_id}: cannot parse all file renames in {finding.path}")
        if isinstance(intent, approved_renames.FileRenamePlan):
            plans[finding.finding_id] = intent.moves
    reused = approved_renames.reused_file_rename_paths(move for moves in plans.values() for move in moves)
    if reused:
        return RefusedReservation("paths used in more than one file rename: " + ", ".join(sorted(reused)))
    return plans


class ReservationRole(StrEnum):
    SOURCE = "source"
    EXISTING_DESTINATION = "existing destination"
    NEW_DESTINATION = "new destination"
    REFERENCE_UPDATE = "reference update"
    NEED = "recorded need"
    WIDENED = "widened path"
    CHECKPOINT_EDIT = "checkpoint edit"


@dataclass(frozen=True)
class ReservedPath:
    path: str
    role: ReservationRole


@dataclass(frozen=True)
class TicketReservation:
    """The paths and edit permissions saved for a ticket."""

    entries: frozenset[ReservedPath]
    base: str = ""
    moves: tuple[FileRename, ...] = ()
    reference_names: frozenset[str] = frozenset()
    scan_path_attributes: bool = False
    crate_roots: frozenset[str] = frozenset()
    _editable: frozenset[str] | None = field(default=None, compare=False, repr=False)

    @cached_property
    def paths(self) -> frozenset[str]:
        return frozenset(entry.path for entry in self.entries)

    @property
    def editable_paths(self) -> frozenset[str]:
        if self._editable is not None:
            return self._editable
        return frozenset(entry.path for entry in self.entries
                         if entry.role not in (ReservationRole.REFERENCE_UPDATE, ReservationRole.CHECKPOINT_EDIT))

    def covers_crate_path(self, path: str) -> bool:
        return any(_under(path, root) for root in self.crate_roots)

    def blocks(self, path: str) -> bool:
        return path in self.paths or self.covers_crate_path(path)

    def crate_overlap(self, other: TicketReservation, own_paths: frozenset[str],
                      other_paths: frozenset[str]) -> frozenset[str]:
        return (frozenset(path for path in own_paths | self.crate_roots if other.covers_crate_path(path))
                | frozenset(path for path in other_paths | other.crate_roots if self.covers_crate_path(path)))

    def overlap(self, other: TicketReservation) -> frozenset[str]:
        return (self.paths & other.paths) | self.crate_overlap(other, self.paths, other.paths)


@dataclass(frozen=True)
class PendingPublication:
    ticket: str
    branch: str
    parent: str
    commit: str
    paths: tuple[str, ...]
    session_dir: str
    phase: str


@dataclass(frozen=True)
class NoPendingPublication:
    pass


_NO_CHECKPOINT_EDITS = frozenset[str]()


@dataclass(frozen=True)
class DestinationPaths:
    """Paths that a proposal creates or edits, classified at its base."""

    new: tuple[str, ...] = ()
    existing: tuple[str, ...] = ()

    @property
    def paths(self) -> tuple[str, ...]:
        return (*self.new, *self.existing)


@dataclass(frozen=True)
class BulkRefusal:
    """A finding released from a bulk ticket for ordinary implementation."""

    finding_id: str
    ticket: str
    reason: str
    at: str


def rule_changed_since_judged(finding: HeldFinding, definitions: Mapping[str, Rule]) -> bool:
    """Whether the catalog has no rule for the finding, or the rule's text is not the text the finding was judged under."""
    definition = definitions.get(base_rule(finding.rule))
    return definition is None or not rule_catalog.judged_text_unchanged(finding.rule_blob, definition)


@dataclass(frozen=True)
class JudgedCommit:
    """The judging ticket's checkpoint, else its start; merge evidence, not a source coordinate."""

    commit: str


@dataclass(frozen=True)
class NoJudgedCommit:
    """The finding's judging ticket is not in the ledger, or names no commit in the repo."""


@dataclass(frozen=True)
class TestFileDestination:
    """The declaring file and inline module that receive a sibling test file."""

    path: str
    module: str


@dataclass(frozen=True)
class SeparateItemMove:
    """The repository has no single declaration for the sibling test file."""


def sibling_test_file_destinations(sources: style_footprint.RevisionTree) -> dict[str, TestFileDestination]:
    """Find test files with one supported declaration in the reached source files."""
    destinations: dict[str, list[TestFileDestination]] = {}
    test_attribute = ("#", "[", "cfg", "(", "test", ")", "]")
    for file in sorted(sources.paths):
        if not file.endswith(".rs"):
            continue
        try:
            spans = declarations.source_spans(sources.text(file))
            if any(span.token.kind == "unknown" for span in spans):
                continue
            words = tuple(span.token.value for span in spans)
            items = style_footprint.source_items(words)
            if items is None:
                continue
            modules = tuple(item for item in items if item.kind == "mod")
            if not modules:
                continue
            crate = sources.crate(file)
            module = style_footprint.file_module(file, crate, sources)
            if (isinstance(module, style_footprint.OutsideCrate)
                    or style_footprint.module_chain(
                        module, sources, crate, {}, conditions=style_footprint.ModulePathConditions.ALLOW_CFG) is not None):
                continue
            parent = PurePosixPath(file)
            for item in modules:
                if item.visibility or words[item.keyword + 2:item.end] != (";",):
                    continue
                attributes = words[item.start:item.keyword]
                parts = tuple(attributes[begin:end] for begin, end in style_footprint.attribute_spans(attributes))
                if (len(parts) not in (1, 2) or parts.count(test_attribute) != 1
                        or tuple(word for part in parts for word in part) != attributes):
                    continue
                paths = tuple(part for part in parts if part != test_attribute)
                if paths:
                    part = paths[0]
                    literal = (re.fullmatch(r'"([^"/\\]+)"', part[4])
                               if len(part) == 6 and part[:4] == ("#", "[", "path", "=") and part[-1] == "]" else None)
                    if literal is None:
                        continue
                    source = parent.parent / literal[1]
                else:
                    directory = parent.parent if parent.name in {"mod.rs", "lib.rs", "main.rs"} else parent.with_suffix("")
                    source = directory / (item.name + ".rs")
                path = str(source)
                if source.name.endswith("_tests.rs") and path in sources.paths:
                    destinations.setdefault(path, []).append(TestFileDestination(file, item.name))
        except (style_footprint.MoveRefused, style_footprint.FootprintError, style_footprint.CheckCouldNotRun,
                UnicodeError, IndexError, ValueError):
            continue
    return {path: choices[0] for path, choices in destinations.items() if len(choices) == 1}


@dataclass(frozen=True)
class FoldedTestFile:
    rule: str
    path: str
    finding_id: str
    before: int
    declaring_file: str


@dataclass(frozen=True)
class UnfoldedRule:
    """What `held unfold-test-files` did for one rule's whole test file moves."""

    rule: str
    restored_unfiled: int
    restored_filed: int
    folds_kept: int
    folds_withdrawn: int


def unfolded_line(item: UnfoldedRule) -> str:
    return (f"{item.rule}: restored unfiled {item.restored_unfiled}, restored filed {item.restored_filed}, "
            + f"folds kept {item.folds_kept}, folds withdrawn {item.folds_withdrawn}")


# The text `_fold_test_file_group` writes; group 1 is the declaring file.
WHOLE_TEST_FILE_MOVE = re.compile(r"Move the whole file \S+ into the inline \S+ module in (\S+)\.")
RUST_FILE_NAME = re.compile(r"[A-Za-z0-9_./-]*[A-Za-z0-9_]\.rs\b")


def _names_file(name: str, path: str) -> bool:
    """Whether a Rust file name from finding text is the repository path's trailing parts."""
    parts, path_parts = name.split("/"), path.split("/")
    return len(parts) <= len(path_parts) and path_parts[-len(parts):] == parts


def moves_into_test_file_destination(finding: HeldFinding, destination: str) -> bool:
    """Whether the finding names the declaring file and no Rust file other than it and the test file."""
    names = tuple(match.group() for match in RUST_FILE_NAME.finditer(finding.text + "\n" + finding.after))
    return any(_names_file(name, destination) for name in names) and all(
        _names_file(name, destination) or _names_file(name, finding.path) for name in names)


@dataclass(frozen=True)
class UnfoldPlan:
    """The item findings to return, the whole test file moves to withdraw, and the counts for each rule."""

    restored: tuple[HeldFinding, ...]
    withdrawn: tuple[str, ...]
    rules: tuple[UnfoldedRule, ...]


@dataclass(frozen=True)
class UnfoldedTestFiles:
    """The counts for each rule and the result of the transaction."""

    rules: tuple[UnfoldedRule, ...]
    status: Literal["unchanged", "verified"]


@dataclass(frozen=True)
class BareDuplicate:
    """A bare rename finding that leaves its decision, the qualified finding it duplicates, and that decision."""

    finding_id: str
    qualified: str
    decision: Path


@dataclass(frozen=True)
class SupersedingJudgment:
    """The newest judgment at a finding's cell under the rule's current text, also newer than its own: an exception
    for a filed finding, any verdict for an unfiled one. Under the text the finding was judged under, it is another
    ticket's judgment of a changed file, which did not hold the finding."""

    judgment_id: int
    verdict: Verdict
    rule_blob: str


@dataclass(frozen=True)
class WithdrawnFinding:
    finding: HeldFinding
    verdict: SupersedingJudgment | RuleBodyChanged


@dataclass(frozen=True)
class KeptForBuild:
    """A superseded finding retained by its build, including accepted checkpoints and merged work."""

    finding: HeldFinding
    verdict: SupersedingJudgment | RuleBodyChanged
    ticket: str


@dataclass(frozen=True)
class Withdrawal:
    """Findings withdrawn by changed rule bodies or newer judgments, and those retained by their builds."""

    withdrawn: tuple[WithdrawnFinding, ...]
    kept: tuple[KeptForBuild, ...]


class OutsideFailure(StrEnum):
    OLD_NAME_PRESENT = "old name still declared in crate"
    NO_PASSING_FILES = "zero passing files"
    SEVERAL_FILES = "several passing files"
    AMBIGUOUS_ITEMS = "ambiguous destination items"
    BODY_FAILED = "body check failed"
    BODY_UNREADABLE = "body unreadable or empty"
    WRONG_OWNER = "owner differs"
    TRAIT_UNCERTAIN = "trait identity uncertain"
    NOT_GAINED = "declaration not gained"
    UNMAPPED = "mapped site not proved"
    CHILD_UNPROVED = "child binding or scope not proved"


@dataclass(frozen=True)
class MappedSiteProof:
    site: declarations.MappedDeclaration


@dataclass(frozen=True)
class GainedFileProof:
    path: str
    declaration: Declaration


@dataclass(frozen=True)
class OutsideCandidate:
    path: str
    declaration: Declaration
    line: int
    unchanged: int
    old_nonblank_count: int
    checks: tuple[OutsideFailure, ...]


@dataclass(frozen=True)
class NoOutsideCandidates:
    """No changed file declared an examined target."""


@dataclass(frozen=True)
class OutsideCandidates:
    items: tuple[OutsideCandidate, ...]

    def __post_init__(self) -> None:
        if not self.items:
            raise ValueError("outside candidates must not be empty")


@dataclass(frozen=True)
class OutsideCandidateCounts:
    """The candidate counts for a follow note."""

    total: int
    passed: int
    check_counts: Mapping[OutsideFailure, int]


@dataclass(frozen=True)
class OutsideRenameNotProven:
    mapped: declarations.MappedSite
    candidates: NoOutsideCandidates | OutsideCandidates | OutsideCandidateCounts
    reasons: tuple[OutsideFailure, ...]


@dataclass(frozen=True)
class OutsideRenameProven:
    declaration: Declaration
    path: str
    line: int
    proof: MappedSiteProof | GainedFileProof


@dataclass(frozen=True)
class NoOutsideEvidence:
    """No outside-rename search read this outcome."""


@dataclass(frozen=True)
class OutsideRenameUnresolved:
    """An outside rename was examined without proof; the finding keeps its state and decision."""

    finding: HeldFinding
    declaration: Declaration
    evidence: OutsideRenameNotProven


def _summarize_candidates(evidence: OutsideRenameNotProven) -> OutsideRenameNotProven:
    if not isinstance(evidence.candidates, OutsideCandidates):
        return evidence
    items = evidence.candidates.items
    counts = OutsideCandidateCounts(len(items), sum(not item.checks for item in items),
                                    Counter(check for item in items for check in set(item.checks)))
    return replace(evidence, candidates=counts)


def outside_evidence_line(evidence: OutsideRenameNotProven) -> str:
    """Count passed candidates first, then failed checks in OutsideFailure order."""
    examined = _summarize_candidates(evidence).candidates
    candidates = "none"
    if isinstance(examined, OutsideCandidateCounts):
        counts, passed = examined.check_counts, examined.passed
        checks = [f"passed: {passed}"] if passed else []
        checks.extend(f"{check}: {count}" for check in OutsideFailure if (count := counts.get(check, 0)))
        candidates = f"{examined.total} ({', '.join(checks)})"
    return (f"outside rename not proved: {', '.join(evidence.reasons)}; candidates: {candidates}; "
            + mapped_evidence_line(evidence.mapped))


def mapped_evidence_line(mapped: declarations.MappedSite) -> str:
    match mapped:
        case declarations.MappedDeclaration(path, line, declaration):
            return f"mapped site {path}:{line} declares {declarations.declaration_line(declaration)}"
        case declarations.MappedNoDeclaration(path, line):
            return f"mapped site {path}:{line} declares no declaration"
        case declarations.UnmappedSite(reason):
            return f"mapped site unresolved: {reason}"


def outside_evidence_suffix(evidence: OutsideRenameNotProven) -> str:
    return ("; " + mapped_evidence_line(evidence.mapped)
            + f"; outside rename not proved: {', '.join(evidence.reasons)}")


@dataclass(frozen=True)
class DeclarationNotRead:
    """The step does not read the finding: not a `.rs` path, no judged commit, a read commit outside the synced
    tip, no named item at its line, or an unfiled finding of a ticket that is still open."""

    finding: HeldFinding


@dataclass(frozen=True)
class DeclarationInPlace:
    """The finding's file did not change since its read commit, or still declares its subject at the synced tip."""

    finding: HeldFinding


@dataclass(frozen=True)
class DeclarationMoved:
    """One other file declares the finding's subject at the synced tip, or a built rename of an approved decision renamed
    the subject or its impl or trait and one file gained the new declaration. A proved outside rename also follows to path and line.

    For a finding on a statement line of a function, the subject is the function, and line is the one statement line of
    the function there that holds the finding's text."""

    finding: HeldFinding
    declaration: Declaration
    path: str
    line: int


@dataclass(frozen=True)
class DeclarationRemoved:
    """Withdraw a finding whose declaration or rename source is gone at the synced tip."""

    finding: HeldFinding
    declaration: Declaration | str
    evidence: NoOutsideEvidence | OutsideRenameNotProven = NoOutsideEvidence()


@dataclass(frozen=True)
class DeclaredInSeveralFiles:
    """Two or more other files declare the finding's subject; a person picks, and the finding stays as it is."""

    finding: HeldFinding
    declaration: Declaration
    paths: tuple[str, ...]
    evidence: NoOutsideEvidence | OutsideRenameNotProven = NoOutsideEvidence()


@dataclass(frozen=True)
class StatementNotFollowed:
    """The function that holds the finding's statement line moved to path, but the finding's text is not on exactly one
    statement line of the function there. The finding stays as it is."""

    finding: HeldFinding
    declaration: Declaration
    path: str
    reason: declarations.StatementRefusal


@dataclass(frozen=True)
class TraitIdentityUncertain:
    """The trait paths cannot be proved equal or different, so the finding stays as it is."""

    finding: HeldFinding
    declaration: Declaration


class TraitIdentity(StrEnum):
    SAME = "same"
    DIFFERENT = "different"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True)
class ResolvedTraitPath:
    """A path with supported imports expanded and no skipped binding of its names."""

    path: tuple[str, ...]


@dataclass(frozen=True)
class UnresolvedTraitPath:
    """An unsupported import or relative path prevents a trait identity proof."""


@dataclass(frozen=True)
class ResolvedTypeArguments:
    """The implementing type's arguments with each supported type path rooted in its revision."""

    words: tuple[str, ...]


@dataclass(frozen=True)
class UnresolvedTypeArguments:
    """An argument cannot be proved to name the same type across revisions."""


@dataclass(frozen=True)
class ResolvedTraitModule:
    """One declared trait's full rooted module path, proved by the crate's file layout."""

    module: str
    declarations: int


@dataclass(frozen=True)
class UnresolvedTraitModule:
    """The path does not prove which declared trait it names."""


@dataclass(frozen=True)
class RootedFileModule:
    """The complete module chain proved by a file's src layout."""

    path: tuple[str, ...]


@dataclass(frozen=True)
class ScopedTraitImport:
    """An import's bindings and blockers in its lexical brace scope."""

    scope: tuple[int, ...]
    bindings: tuple[tuple[str, tuple[str, ...]], ...]
    blocked: frozenset[str]
    glob: bool


@dataclass(frozen=True)
class FileTraitImports:
    """Compact import facts and brace ranges from one file scan."""

    imports: tuple[ScopedTraitImport, ...]
    blocks: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class PlainModuleLinks:
    """Unconditional module declarations at the file level."""

    names: tuple[str, ...]


@dataclass(frozen=True)
class UnprovedModuleLinks:
    """The file has a module path attribute that the reader cannot prove."""


@dataclass(frozen=True)
class UnreadableFileModule:
    """The file has no proved module chain in its crate's src layout."""


@dataclass(frozen=True)
class DeclaredInAnotherCrate:
    """The subject of a filed finding moved to a file in another crate. Its decision is per crate, so it stays."""

    finding: HeldFinding
    declaration: Declaration
    path: str
    evidence: NoOutsideEvidence | OutsideRenameNotProven = NoOutsideEvidence()


@dataclass(frozen=True)
class DeclarationRenamed:
    """A filed rename finding whose own change is in the code. Its declaration is gone, and its after name is declared
    with the same keyword and owner, or the owner's name after the built renames, in its file or in the one file that
    gained it. The finding is built there."""

    finding: HeldFinding
    declaration: Declaration
    renamed: Declaration
    path: str
    line: int


@dataclass(frozen=True)
class RenameAwaitingApproval:
    """A filed rename whose change is in the code, as DeclarationRenamed reads it, in a decision the user has not
    approved. Built means approved and in the code, so the finding stays filed, with no line, until the answer."""

    finding: HeldFinding


@dataclass(frozen=True)
class DeclarationGoneFromFile:
    """No file declares a filed finding's subject at the synced tip, and its file is still there. The finding stays
    filed until a person waives it or declares the item again."""

    finding: HeldFinding
    declaration: Declaration
    evidence: NoOutsideEvidence | OutsideRenameNotProven = NoOutsideEvidence()


@dataclass(frozen=True)
class NoRenamedSite:
    """The finding is not a filed rename of its own declaration, no file gained its after name with the same keyword
    and owner, or the applied check finds the rename not applied there."""


@dataclass(frozen=True)
class UnqualifiedName:
    """A rename's before is one name, or a type finding's item head: it can name any item of that name."""


@dataclass(frozen=True)
class ModuleQualified:
    """A rename's before is a path whose last qualifier is a module (it does not start upper case): it names a module
    item of a file of that module."""

    module: str


@dataclass(frozen=True)
class SelfQualified:
    """A rename's before is a `Self::` path: its owner must be read at the built finding's line."""


@dataclass(frozen=True)
class TypeQualified:
    """A rename's before is a path whose last qualifier is a type or trait: it names an item of that impl or trait, or a
    variant of that enum."""

    type_name: str


RenameScope = UnqualifiedName | ModuleQualified | SelfQualified | TypeQualified


@dataclass(frozen=True)
class ItemRename:
    """The old and new name of one item, as a built rename or type finding gives them, and the items its old name can
    name."""

    old: str
    new: str
    scope: RenameScope


@dataclass(frozen=True)
class NoItemRename:
    """The finding does not rename one item: its before and after are not one name pair, its qualifier is not one name,
    or a type finding changes more than one name."""


@dataclass(frozen=True)
class BuiltRename:
    """A built rename with its read site, its build site, and its decision.

    The before name resolves at before_commit; the after name resolves at commit.
    """

    rename: ItemRename
    path: str
    commit: str
    before_path: str
    before_commit: str
    proposal: Path
    before_position: ImplPosition
    position: ImplPosition


@dataclass(frozen=True)
class BuiltRenameEvidence:
    """Built findings and their rename sites at one ledger version and repository tip."""

    findings: tuple[HeldFinding, ...]
    renames: tuple[BuiltRename, ...]


@dataclass(frozen=True)
class UnrestrictedTraitMembership:
    """The declaration is not an impl or trait member, so trait membership does not restrict it."""


@dataclass(frozen=True)
class RequiredTraitMembership:
    """A destination must retain the source member's trait relationship, with any proved trait rename."""

    implemented_trait: TraitMembership
    commit: str
    path: str


TraitRequirement = UnrestrictedTraitMembership | RequiredTraitMembership


def _trait_requirement(item: DeclaredItem, commit: str, path: str) -> TraitRequirement:
    return (RequiredTraitMembership(item.implemented_trait, commit, path) if isinstance(item.declaration.owner, ImplOrTraitItem)
            else UnrestrictedTraitMembership())


@dataclass(frozen=True)
class RenamedByBuilds:
    """The finding's declaration with the new names that built renames of approved decisions gave its item, the impl
    or trait that holds it, or both."""

    declaration: Declaration
    trait_requirement: TraitRequirement


@dataclass(frozen=True)
class NoBuiltRename:
    """No built rename of an approved decision gives the finding's item or its impl or trait a new name."""


@dataclass(frozen=True)
class RefusedBuiltRename:
    """The built-rename reader examined this crate's subject but could not authorize its follow."""


BuiltRenaming = RenamedByBuilds | NoBuiltRename | RefusedBuiltRename | TraitIdentityUncertain


def _module_name(path: str) -> str:
    """The file's module: crate for src/lib.rs and src/main.rs, its directory for mod.rs or other lib.rs and main.rs,
    else its stem."""
    file = PurePosixPath(path)
    if file.parent.name == "src" and file.stem in ("lib", "main"):
        return "crate"
    return file.parent.name if file.stem in ("mod", "lib", "main") else file.stem


# A type finding's item head: its keyword, its name and the rest of the item.
_ITEM_HEAD = re.compile(rf"(fn|struct|enum|union|trait|type|const|static|mod)\s+({style_footprint.IDENTIFIER.pattern})(.*)", re.DOTALL)


def _item_rename(kind: str, before: str, after: str) -> ItemRename | NoItemRename:
    """The item rename a finding names.

    A rename gives the last path segment of before and of after; a note after `;` in after is not part of the name.
    The segment before the old name sets the scope: none, `Self`, a type or trait (upper case) or a module. A type
    finding gives the item name when only that name changes.
    A field form such as `Owner.field` gives none.
    """
    if kind == "rename":
        *qualifier, old = before.strip().split("::")
        new = after.split(";", 1)[0].strip().split("::")[-1]
        if old == new or not style_footprint.IDENTIFIER.fullmatch(old) or not style_footprint.IDENTIFIER.fullmatch(new):
            return NoItemRename()
        if not qualifier:
            return ItemRename(old, new, UnqualifiedName())
        if not style_footprint.IDENTIFIER.fullmatch(qualifier[-1]):
            return NoItemRename()
        if qualifier[-1] == "Self":
            return ItemRename(old, new, SelfQualified())
        if qualifier[-1].removeprefix("r#")[0].isupper():
            return ItemRename(old, new, TypeQualified(qualifier[-1]))
        return ItemRename(old, new, ModuleQualified(qualifier[-1].removeprefix("r#")))
    if kind == "type":
        old_head = _ITEM_HEAD.fullmatch(before.strip())
        new_head = _ITEM_HEAD.fullmatch(after.strip())
        if (old_head and new_head and old_head[1] == new_head[1] and old_head[3] == new_head[3]
                and old_head[2] != new_head[2]):
            return ItemRename(old_head[2], new_head[2], UnqualifiedName())
    return NoItemRename()


@dataclass(frozen=True)
class KeptForOpenBuild:
    """A finding whose declaration is gone from its file, kept because a ticket that is not final builds it.

    A declaration that moved to several files or to another crate is left instead.
    """

    finding: HeldFinding
    ticket: str


@dataclass(frozen=True)
class FindingSite:
    """A finding's source evidence at the tip; it says nothing about cell coverage."""

    finding: HeldFinding
    evidence: SiteEvidence


DeclarationOutcome = (DeclarationNotRead | DeclarationInPlace | DeclarationMoved | DeclarationRemoved
                      | DeclaredInSeveralFiles | DeclaredInAnotherCrate | DeclarationRenamed | RenameAwaitingApproval
                      | DeclarationGoneFromFile | KeptForOpenBuild | TraitIdentityUncertain | OutsideRenameUnresolved
                      | StatementNotFollowed | FindingSite)
def _follow_outcome_summary(outcome: DeclarationOutcome) -> DeclarationOutcome:
    """Keep the candidate counts that follow prints."""
    if (isinstance(outcome, DeclarationRemoved | DeclarationGoneFromFile | DeclaredInSeveralFiles
                   | DeclaredInAnotherCrate | OutsideRenameUnresolved)
            and isinstance(outcome.evidence, OutsideRenameNotProven)
            and isinstance(outcome.evidence.candidates, OutsideCandidates)):
        return replace(outcome, evidence=_summarize_candidates(outcome.evidence))
    return outcome


# The outcomes that leave a finding as it is for a person to waive or fix in the code.
DeclarationLeft = (DeclaredInSeveralFiles | DeclaredInAnotherCrate | DeclarationGoneFromFile | TraitIdentityUncertain
                   | OutsideRenameUnresolved | StatementNotFollowed)


@dataclass(frozen=True)
class DeclarationReading:
    """Where each finding's declaration is at the synced tip, one outcome per finding read, in the order given."""

    tip: str
    outcomes: tuple[DeclarationOutcome, ...]


def _rust_outside_refusal(value: object) -> OutsideRenameNotProven:
    """Decode the outside-rename refusal in a finding reply."""
    proof = json_object(value)
    mapped = json_object(proof["mapped"])
    site: declarations.MappedSite
    match mapped["kind"]:
        case "mapped_declaration":
            site = declarations.MappedDeclaration(text(mapped["path"]), number(mapped["line"]),
                                                  style_finding.declaration(mapped["declaration"]))
        case "mapped_no_declaration":
            site = declarations.MappedNoDeclaration(text(mapped["path"]), number(mapped["line"]))
        case "unmapped_site":
            site = declarations.UnmappedSite(declarations.MappingFailure(text(mapped["reason"])))
        case kind:
            raise LedgerError(f"cargo style returned unknown mapped evidence {kind!r}")
    candidates = json_object(proof["candidates"])
    examined: OutsideCandidates | OutsideCandidateCounts | NoOutsideCandidates
    if candidates["kind"] == "examined_candidates" and "check_counts" in candidates:
        counts = {OutsideFailure(key): number(count) for key, count in json_object(candidates["check_counts"]).items()}
        examined = OutsideCandidateCounts(number(candidates["total"]), number(candidates["passed"]), counts)
    elif candidates["kind"] == "examined_candidates":
        examined = OutsideCandidates(tuple(
            OutsideCandidate(text(item["path"]), style_finding.declaration(item["declaration"]),
                                          number(item["line"]), number(item["unchanged"]),
                                          number(item["old_nonblank_count"]),
                                          tuple(OutsideFailure(text(check))
                                                for check in json_list(item["checks"])))
            for item in map(json_object, json_list(candidates["items"]))))
    else:
        examined = NoOutsideCandidates()
    reasons = tuple(OutsideFailure(text(reason)) for reason in json_list(proof["reasons"]))
    return OutsideRenameNotProven(site, examined, reasons)


def _rust_outside(value: object) -> OutsideRenameProven | OutsideRenameNotProven | NoOutsideEvidence:
    row = json_object(value)
    if row["status"] == "not_applicable":
        return NoOutsideEvidence()
    if row["status"] == "not_proven":
        return _rust_outside_refusal(row)
    if row["status"] != "proven":
        raise LedgerError("unknown outside rename result")
    proof = json_object(row["proof"])
    match proof["kind"]:
        case "mapped_site_proof":
            site = json_object(proof["site"])
            evidence = MappedSiteProof(declarations.MappedDeclaration(
                text(site["path"]), number(site["line"]), style_finding.declaration(site["declaration"])))
        case "gained_file_proof":
            evidence = GainedFileProof(text(proof["path"]), style_finding.declaration(proof["declaration"]))
        case _:
            raise LedgerError("unknown outside rename evidence")
    return OutsideRenameProven(style_finding.declaration(row["declaration"]), text(row["path"]), number(row["line"]), evidence)


def _built_endpoint(row: dict[str, object]) -> BuiltRename:
    def position(value: object) -> ImplPosition:
        if value == "file":
            return FileLevelImpl()
        return UnprovedImplPosition() if value == "unproved" else BlockScopedImpl(number(value))

    owner = json_object(row["scope"])
    scope: RenameScope = (TypeQualified(text(owner["type"])) if "type" in owner else
                          ModuleQualified(text(owner["module"])) if "module" in owner else UnqualifiedName())
    return BuiltRename(ItemRename(text(row["old"]), text(row["new"]), scope), text(row["path"]),
                       text(row["commit"]), text(row["before_path"]), text(row["before_commit"]),
                       Path(text(row["proposal"])), position(row["before_position"]), position(row["position"]))


def _rust_finding_anchor(value: Mapping[str, object]) -> FindingAnchor:
    return FindingAnchor(text(value["commit"]), text(value["path"]), number(value["line"]))


def _rust_site_evidence(value: object) -> SiteEvidence:
    row = json_object(value)
    match row["status"]:
        case "unchanged":
            location = json_object(row["site"])
            return UnchangedSite(text(location["path"]), number(location["line"]),
                                              _rust_finding_anchor(json_object(row["anchor"])))
        case "needs_judgment":
            return NeedsJudgment(text(row["reason"]))
        case "filing_eligible_without_history":
            return FilingEligibleWithoutHistory(text(row["path"]), number(row["line"]))
        case status:
            raise LedgerError(f"cargo style finding returned unknown site evidence {status!r}")


def _rust_declaration_outcome(finding: HeldFinding, answer: Mapping[str, object]) -> DeclarationOutcome:
    row = json_object(answer["declaration"])
    status = row["status"]
    match status:
        case "declaration_not_read":
            return DeclarationNotRead(finding)
        case "declaration_in_place":
            return DeclarationInPlace(finding)
        case "rename_awaiting_approval":
            return RenameAwaitingApproval(finding)
        case "kept_for_open_build":
            return KeptForOpenBuild(finding, text(row["ticket"]))
        case "finding_site":
            return FindingSite(finding, _rust_site_evidence(answer["site_evidence"]))
        case _:
            pass
    subject = row["declaration"]
    if status == "declaration_removed" and isinstance(subject, str):
        return DeclarationRemoved(finding, subject)
    subject = style_finding.declaration(subject)
    if status == "outside_rename_unresolved":
        return OutsideRenameUnresolved(finding, subject, _rust_outside_refusal(answer["outside_rename"]))
    evidence = (_rust_outside_refusal(answer["outside_rename"]) if row.get("evidence") == "outside_rename_not_proven"
                else NoOutsideEvidence())
    match status:
        case "declaration_moved":
            return DeclarationMoved(finding, subject, text(row["path"]), number(row["line"]))
        case "declaration_removed":
            return DeclarationRemoved(finding, subject, evidence)
        case "declared_in_several_files":
            return DeclaredInSeveralFiles(finding, subject, tuple(map(text, json_list(row["paths"]))), evidence)
        case "declared_in_another_crate":
            return DeclaredInAnotherCrate(finding, subject, text(row["path"]), evidence)
        case "declaration_renamed":
            return DeclarationRenamed(finding, subject, style_finding.declaration(row["renamed"]),
                                                   text(row["path"]), number(row["line"]))
        case "declaration_gone_from_file":
            return DeclarationGoneFromFile(finding, subject, evidence)
        case "trait_identity_uncertain":
            return TraitIdentityUncertain(finding, subject)
        case "statement_not_followed":
            return StatementNotFollowed(finding, subject, text(row["path"]),
                                                      declarations.StatementRefusal(text(row["reason"])))
        case _:
            raise LedgerError(f"cargo style finding returned unknown declaration proof {status!r}")


@dataclass(frozen=True)
class QuietFollowProof:
    """Inputs that let a quiet declaration result survive a new tip."""

    witness: str
    in_place: bool
    ancestry: tuple[tuple[str, bool], ...]
    explicit_paths: tuple[str, ...]
    scope: tuple[CellInputScope, str] | None
    site_inputs: str


@dataclass
class QuietFollowRead:
    """Collect the tip inputs of a quiet declaration result."""

    tip: RepositoryTip
    ancestry: dict[str, bool] = field(default_factory=dict)
    explicit_paths: tuple[str, ...] = ()
    scope: tuple[CellInputScope, str] | None = None
    reusable: bool = True


@dataclass(frozen=True)
class HeldReservationRelease:
    """What a ticket merge did with the reservation the ticket's checkpoint kept: the line to print, and whether it stays held."""

    line: str
    still_held: bool
    holder_claim: bool = False


@dataclass(frozen=True)
class FindingNotBuilt:
    """A merged ticket's finding that stays filed for a later ticket."""

    finding_id: str
    cause: RenameNotApplied | NoAppliedCheck | OuterBindingBlocked | OuterBindingUnproved


@dataclass(frozen=True)
class MergedWithPendingHolderRelease:
    """A completed merge with holder claims that still need a phase record check."""

    not_built: tuple[FindingNotBuilt, ...]
    line: str


TicketMergeResult = tuple[FindingNotBuilt, ...] | HeldReservationRelease | MergedWithPendingHolderRelease


class _HolderReleaseCheckRefused(Exception):
    """The holder release check cannot verify its inputs."""


@dataclass(frozen=True)
class BuiltAtMerge:
    """A filed finding that a plain merge built, and the person who read the code when the applied check could not."""

    finding_id: str
    merge: str
    reading: PersonReading


def built_at_merge_line(item: BuiltAtMerge) -> str:
    reader = f", read by {item.reading.by}" if isinstance(item.reading, ReadByPerson) else ""
    return f"built {item.finding_id} at {item.merge[:7]}{reader}"


@dataclass(frozen=True)
class TicketJudgment:
    """The latest judgment a ticket recorded for one cell."""

    judgment_id: int
    rule: str
    path: str
    commit: str
    verdict: Verdict
    declared_scope: DeclaredInputScope
    reads: ReadFiles | NoReadFiles = NO_READ_FILES


class HeldCellCorrectionMode(StrEnum):
    PREVIEW = "preview"
    APPLY = "apply"


class HeldCellCorrectionState(StrEnum):
    WOULD_CORRECT = "would correct"
    CORRECTED = "corrected"
    ALREADY_CORRECTED = "already corrected"


@dataclass(frozen=True)
class CleanCellHeldCorrection:
    """A merged ticket's clean cell, with the live findings that prove it must be held."""

    ticket: str
    rule: str
    path: str
    judgment_id: int
    finding_ids: tuple[str, ...]
    state: HeldCellCorrectionState


def held_cell_correction_line(correction: CleanCellHeldCorrection) -> str:
    return (f"{correction.state}: {correction.ticket}: {correction.rule} {correction.path}: clean -> held; "
            + "open rows: " + ", ".join(correction.finding_ids))


@dataclass(frozen=True)
class CarriedVerdict:
    """A ticket verdict to restamp at the checkpoint, with the input it has there."""

    judgment_id: int
    scope: CellInputScope
    fingerprint: str


@dataclass(frozen=True)
class CarriedTypesFinding:
    """An open types site followed through a proven binding rename without a new judgment."""

    finding: HeldFinding
    line: int
    text: str


@dataclass(frozen=True)
class BindingCarryForward:
    """The types verdicts and open sites that can cross one ticket's binding renames."""

    verdicts: tuple[CarriedVerdict, ...] = ()
    findings: tuple[CarriedTypesFinding, ...] = ()


@dataclass(frozen=True)
class CheckpointRestamps:
    """The ticket's latest judgments and the removed rows on their cells as read before the write lock, and the verdicts they carry."""

    latest: tuple[TicketJudgment, ...]
    removals: frozenset[tuple[int, str, str, str, str]]
    carried: tuple[CarriedVerdict, ...]


class _StyleTipRestamps(CheckpointRestamps):
    """The style branch points to the checkpoint that supplied the verdicts."""


@dataclass(frozen=True)
class NoRestamps:
    """The move carries no verdict: it reaches no checkpoint, or the ticket's start is not under it."""


@dataclass(frozen=True)
class StoredStyleBranch:
    """The style merge branch the last sync stored."""

    name: str


@dataclass(frozen=True)
class NoStoredStyleBranch:
    """No sync stored a style merge branch."""


StyleBranch = StoredStyleBranch | NoStoredStyleBranch


def not_built_line(repo: Path, item: FindingNotBuilt) -> str:
    if isinstance(item.cause, OuterBindingBlocked | OuterBindingUnproved):
        return f"not built {item.finding_id}: {item.cause.reason}"
    if isinstance(item.cause, RenameNotApplied):
        return f"not built {item.finding_id}: rename not applied in {item.cause.path}"
    return (f"not built {item.finding_id}: {item.cause.kind} has no applied check; mark it built with "
            + f"style_ledger.py held built --repo {repo} --id {item.finding_id} after checking")


@dataclass(frozen=True)
class NoPendingHandoffs:
    """Every hand-off has reached the branch point."""


@dataclass(frozen=True)
class PendingHandoffs:
    count: int
    oldest_pending_since: datetime


class SummaryJSON(TypedDict):
    rules_done: int
    rules_total: int
    unclassified_rules: int
    cells_current_pct: float
    stale: int
    proposals: int
    waiting_to_merge_back: int
    oldest_waiting: str | None
    synced_at: str
    synced_tip: str


@dataclass(frozen=True)
class StyleLedgerSummary:
    rules_done: int
    rules_total: int
    unclassified_rules: int
    cells_current_pct: float
    stale: int
    proposals: int
    waiting: PendingHandoffs | NoPendingHandoffs
    synced_at: datetime
    synced_tip: str

    def to_json(self) -> SummaryJSON:
        return {
            "rules_done": self.rules_done, "rules_total": self.rules_total,
            "unclassified_rules": self.unclassified_rules, "cells_current_pct": self.cells_current_pct,
            "stale": self.stale, "proposals": self.proposals,
            "waiting_to_merge_back": self.waiting.count if isinstance(self.waiting, PendingHandoffs) else 0,
            "oldest_waiting": self.waiting.oldest_pending_since.isoformat() if isinstance(self.waiting, PendingHandoffs) else None,
            "synced_at": self.synced_at.isoformat(), "synced_tip": self.synced_tip,
        }


class WidenedPath(TypedDict):
    """A path that a person added to an approved proposal ticket outside its findings, with the reason."""

    path: str
    reason: str
    widened_by: str
    widened_at: str


def widened_line(widened: WidenedPath) -> str:
    return f"widened: {widened['path']} — {widened['reason']} ({widened['widened_by']}, {widened['widened_at']})"


class YieldedPath(TypedDict):
    """A file that a ticket gave up to product work, and when."""

    path: str
    yielded_at: str


def yielded_line(yielded: YieldedPath) -> str:
    return f"yielded: {yielded['path']} ({yielded['yielded_at']})"


class RemovedCell(TypedDict):
    """A ticket cell whose file the ticket's own commits deleted, the commit that deleted it, and its state line."""

    rule: str
    path: str
    commit: str
    state: str


def removed_cell(ticket_id: str, rule: str, path: str, commit: str) -> RemovedCell:
    return RemovedCell(rule=rule, path=path, commit=commit, state=f"removed by ticket {ticket_id} at {commit[:7]}")


def removed_line(removed: RemovedCell) -> str:
    return f"{removed['rule']} {removed['path']}: {removed['state']}"


@dataclass(frozen=True)
class BatchOwner:
    """The durable batch intent that exclusively owns a ticket claim."""

    batch: str

    def __post_init__(self) -> None:
        if not self.batch:
            raise ValueError("a batch owner requires a batch id")


@dataclass(frozen=True)
class UnbatchedTicket:
    """An ordinary or legacy ticket has no batch recovery owner."""


UNBATCHED_TICKET = UnbatchedTicket()


@dataclass(frozen=True)
class UnrestrictedTicketOwner:
    """Ordinary ticket operations do not require a batch recovery owner."""


_UNRESTRICTED_TICKET_OWNER = UnrestrictedTicketOwner()


@dataclass(frozen=True)
class AnyAllowedTicketState:
    """The transition can start from any state that it allows."""


_ANY_ALLOWED_TICKET_STATE = AnyAllowedTicketState()


class TicketBatchMismatch(LedgerError):
    def __init__(self, ticket: str, owner: BatchOwner | UnbatchedTicket) -> None:
        description = f"batch {owner.batch}" if isinstance(owner, BatchOwner) else "no batch owner"
        super().__init__(f"{ticket}: kept unchanged; ledger records {description}")


class TicketPathOverlap(LedgerError):
    def __init__(self, paths: frozenset[str], holder: str) -> None:
        super().__init__(f"overlap: {', '.join(sorted(paths))} held by ticket {holder}")


class TicketReservationRefused(LedgerError):
    """The ticket cannot reserve its proposed paths."""


class TicketRecord(TypedDict):
    id: str
    unit: str
    kind: TicketKind
    family: str
    rule: str
    crate: str
    files: list[str]
    cells: list[list[str]]
    sites: list[dict[str, object]]
    rules: list[str]
    rule_blobs: dict[str, str]
    state: TicketState
    branch: str
    base: str
    proposal: str
    finding_ids: list[str]
    checkpoint: str
    created_at: str
    updated_at: str
    widened: tuple[WidenedPath, ...]
    yielded: tuple[YieldedPath, ...]
    removed: tuple[RemovedCell, ...]


@dataclass(frozen=True)
class UnjudgedTicketCell:
    rule: str
    path: str


@dataclass(frozen=True)
class ProposalCell:
    """A rule and file cell of a proposal ticket that record takes."""

    rule: str
    path: str


@dataclass(frozen=True)
class UnreadableCode:
    """The file is not UTF-8 or does not tokenize, so the paths it writes are not known."""


@dataclass(frozen=True)
class FileYield:
    """A yield that frees no finding: the ticket is not a proposal ticket, so it gives up only its file."""


@dataclass(frozen=True)
class FindingYield:
    """The findings that a proposal ticket's yield frees, and the commit whose code showed that no kept finding
    needs them."""

    freed: tuple[str, ...]
    read_commit: str


@dataclass(frozen=True)
class YieldedFinding:
    """An ID yield releases this finding for the stated reason."""

    finding_id: str
    reason: str


def _code_words(content: bytes | Folder | MissingFile) -> tuple[str, ...] | UnreadableCode:
    """The code words of a Rust file, each without its `r#`, with no comment. A missing file has none."""
    if not isinstance(content, bytes):
        return ()
    try:
        text = content.decode()
    except UnicodeDecodeError:
        return UnreadableCode()
    code = declarations.source_tokens(text)
    if any(token.kind == "unknown" for token in code):
        return UnreadableCode()
    return tuple(token.value.removeprefix("r#") for token in code)


def _glob_sources(prefix: tuple[str, ...], home: style_footprint.CrateModule,
                  inline: tuple[str, ...]) -> tuple[tuple[str, ...], ...] | style_footprint.UnresolvedPath:
    """The modules of the crate, as paths under `crate`, that a glob use with prefix can import from.

    In a module file of the crate, an anchored path resolves from the file's module and the inline modules around the
    glob; any other path can start at the crate's library name or at a child of that module. A file outside the crate
    root folder is the root of another crate, so only a path from the library name reaches the crate.
    """
    anchored = bool(prefix) and prefix[0] in style_footprint.PATH_ANCHORS
    if isinstance(home, style_footprint.OutsideCrate):
        return () if anchored else (prefix[1:],)
    scope = (*home, *inline)
    if not anchored:
        return prefix[1:], (*scope, *prefix)
    target = style_footprint.resolved_module(prefix, scope)
    return target if isinstance(target, style_footprint.UnresolvedPath) else (target,)


# A text that can hold a `path` attribute: the word, then `=` or a comment before it. Only such a file is tokenized.
PATH_ATTRIBUTE_TEXT = re.compile(r"\bpath\s*(?:=|/[/*])")
PLAIN_STRING = re.compile(r'"([^"\\]*)"')


@dataclass(frozen=True)
class MountedFile:
    """A `path` attribute: the file that declares it, and each repository path its literal can name. A reading that
    leaves the repository starts with `..`."""

    declaring: str
    readings: tuple[str, ...]


@dataclass(frozen=True)
class MountedFolder:
    """A `path` attribute on an inline module: the file that declares it, and each repository folder its literal can
    name. The module's code is in the declaring file; the folder holds the files that its `mod` items mount."""

    declaring: str
    readings: tuple[str, ...]


@dataclass(frozen=True)
class UnreadPathAttribute:
    """A `path` attribute whose file the scan cannot name, so it can mount any file."""

    declaring: str
    reason: str


class PathAttributeMode(StrEnum):
    DIRECT = "direct"
    CONDITIONAL = "conditional"


@dataclass(frozen=True)
class PathAttributeMeta:
    """A path attribute meta item, excluding cfg predicates and unrelated attribute arguments."""
    begin: int
    index: int
    end: int
    mode: PathAttributeMode


def path_attribute_metas(words: tuple[str, ...]) -> tuple[PathAttributeMeta, ...]:
    """Interpret attribute roles once: only cfg_attr payloads recursively contain attributes."""
    words = tuple(word.removeprefix("r#") for word in words)
    ends = style_footprint.delimiter_ends(words)
    result: list[PathAttributeMeta] = []

    def meta(begin: int, start: int, stop: int, mode: PathAttributeMode) -> None:
        if words[start:start + 1] == ("path",) and words[start + 1:start + 2] != ("::",):
            result.append(PathAttributeMeta(begin, start, stop, mode))
        elif words[start:start + 2] == ("cfg_attr", "("):
            finish = ends.get(start + 1, stop)
            cursor = start + 2
            # The first comma-delimited argument is a predicate, never an attribute.
            parts: list[tuple[int, int]] = []
            part = cursor
            while cursor < finish:
                if words[cursor] in {"(", "[", "{"}:
                    cursor = ends.get(cursor, finish)
                elif words[cursor] == ",":
                    parts.append((part, cursor))
                    part = cursor + 1
                cursor += 1
            parts.append((part, finish))
            for part, end in parts[1:]:
                if part < end:
                    meta(begin, part, end, PathAttributeMode.CONDITIONAL)

    for begin, end in style_footprint.attribute_spans(words):
        opening = begin + (2 if words[begin + 1] == "!" else 1)
        meta(begin, opening + 1, end - 1, PathAttributeMode.DIRECT)
    return tuple(result)


def _path_attributes(path: str, content: bytes) -> tuple[MountedFile | MountedFolder | UnreadPathAttribute, ...]:
    """The `path` attributes of a Rust file, also those inside `cfg_attr`, read from its code words.

    Rust reads the literal from the module's folder (`_module_folders`). On an inline module the literal names a
    folder, not a file. Each reading is kept, also the declaring file's folder, so a caller can require that all of
    them stay in one crate. A literal that is not a plain string, an absolute path, an attribute in a macro (an inner
    attribute reads as one) and a file that does not read as code are unread.
    """
    try:
        text = content.decode()
    except UnicodeDecodeError:
        return (UnreadPathAttribute(path, "is not UTF-8"),) if PATH_ATTRIBUTE_TEXT.search(content.decode(errors="replace")) else ()
    if not PATH_ATTRIBUTE_TEXT.search(text):
        return ()
    words = _code_words(content)
    if isinstance(words, UnreadableCode):
        return (UnreadPathAttribute(path, "does not tokenize"),)
    ends = style_footprint.delimiter_ends(words)
    macros = style_footprint.macro_spans(words, ends)
    blocks = style_footprint.import_context(words).module_blocks
    owners = style_footprint.attribute_owners(words)
    file = PurePosixPath(path)
    read: list[tuple[int, tuple[int, ...], str | UnreadPathAttribute]] = []
    for attribute in path_attribute_metas(words):
        begin, index = attribute.begin, attribute.index
        literal = (PLAIN_STRING.fullmatch(words[index + 2])
                   if words[index + 1:attribute.end][:1] == ("=",)
                   and attribute.end == index + 3 else None)
        chain = tuple(sorted(block for block in blocks if block < index < ends.get(block, len(words))))
        if any(start < index < stop for start, stop in macros):
            read.append((begin, chain, UnreadPathAttribute(path, "holds a path attribute in a macro")))
        elif literal is None or literal.group(1).startswith("/"):
            read.append((begin, chain, UnreadPathAttribute(path, "holds a path attribute that is not a relative string")))
        else:
            read.append((begin, chain, literal.group(1)))
    # The `{` of each inline module whose outer path attribute names its folder.
    inline_owner = {begin: owners[begin] + 2 for begin, _, _ in read
                    if owners.get(begin) is not None and words[owners[begin]] == "mod" and owners[begin] + 2 in blocks}
    folders: dict[int, tuple[str, ...]] = {}
    for begin, _, relative in read:
        if begin in inline_owner and isinstance(relative, str):
            folders[inline_owner[begin]] = (*folders.get(inline_owner[begin], ()), relative)
    result: list[MountedFile | MountedFolder | UnreadPathAttribute] = []
    for begin, chain, relative in read:
        if isinstance(relative, UnreadPathAttribute):
            result.append(relative)
            continue
        readings = tuple(sorted({posixpath.normpath(str(folder / relative))
                                 for folder in {file.parent, *_module_folders(file, chain, words, folders)}}))
        result.append(MountedFolder(path, readings) if begin in inline_owner else MountedFile(path, readings))
    return tuple(result)


def _module_folders(file: PurePosixPath, chain: tuple[int, ...], words: tuple[str, ...],
                    folders: dict[int, tuple[str, ...]]) -> set[PurePosixPath]:
    """The folders that Rust reads a `path` literal from, inside the inline modules that open at chain.

    It starts at the file's folder. An inline module moves to its name, under the file's stem first in a file that is
    not `mod.rs`, `lib.rs` or `main.rs`, and also to the folder that each of its `path` attributes names: a `cfg_attr`
    attribute can be inactive, so a reading is only added, never replaced. A file that another `path` attribute
    mounts reads as `mod.rs`, so both forms are kept.
    """
    stems = ("",) if file.name in {"mod.rs", "lib.rs", "main.rs"} else ("", file.stem)
    states = {(file.parent, stem) for stem in stems}
    for block in chain:
        states = ({(folder.joinpath(*filter(None, (stem, words[block - 1]))), "") for folder, stem in states}
                  | {(folder / literal, "") for folder, _ in states for literal in folders.get(block, ())})
    return {folder for folder, _ in states}


@dataclass(frozen=True)
class PinnedRuleText:
    rule_id: str
    blob: str
    text: bytes


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class Judgment:
    rule_blob: str
    input_fingerprint: str
    commit: str
    verdict: Verdict
    input_scope: CellInputScope
    declared_scope: DeclaredInputScope
    reads: ReadFiles | NoReadFiles = NO_READ_FILES
    ticket: str = ""


@dataclass
class CellTipReads:
    """The synced inputs that can change the cell's decision."""

    ancestor: Callable[[str], bool]
    commits: set[str] = field(default_factory=set)
    scopes: set[CellInputScope] = field(default_factory=set)
    file_sets: set[tuple[str, ...]] = field(default_factory=set)
    branch: bool = False

    def encode(self) -> str:
        if not (self.commits or self.scopes or self.file_sets or self.branch):
            return ""
        return json.dumps((sorted(self.commits), sorted(self.scopes), sorted(self.file_sets), self.branch))


@dataclass(frozen=True)
class RuleGenerationChange:
    """One reconciled identity transition and fresh current-text evidence recorded before it."""

    rule: str
    previous_blob: str
    generation: int
    current_blob: str
    fresh_judgments: tuple[int, ...]


@dataclass(frozen=True)
class UnseenTip:
    """No sync finished the tip."""


@dataclass(frozen=True)
class LintCoverage:
    has_runs: bool
    passed: bool
    diagnostics: dict[str, int]
    rule_blobs: dict[str, str]
    run: int | None = None


# A symlink is a blob too, but its content is a path, not Rust.
REGULAR_FILE_MODES = ("100644", "100755")
SEARCH_DOMAIN_VERSION = 1


@dataclass(frozen=True)
class SearchDomain:
    """The regular files at one commit that match one pathspec list, stored as one object group."""

    group: str
    blobs: tuple[str, ...]
    blob_set: frozenset[str]
    # Each blob's paths, in path order.
    paths: dict[str, tuple[str, ...]]


@dataclass(frozen=True)
class RepositoryTip:
    commit: str
    tree: str
    blobs: dict[str, str]
    # Deepest first, so the first that holds a path is its innermost crate.
    crate_dirs: tuple[str, ...]
    rust_files: tuple[str, ...]
    entries: dict[str, TreeEntry]
    read_objects: tuple[str, ...]

    @cached_property
    def _inventory_source(self) -> style_config.ReaderSource:
        return style_config.ticket_source()

    @cached_property
    def _crate_owners(self) -> dict[str, str]:
        paths = (*self.rust_files, *self.crate_dirs)
        owners = cast(list[str], _decision(_inventory_writer(), "rule-tree-owners", self.crate_dirs, paths))
        return dict(zip(paths, owners, strict=True))

    def crate(self, path: str) -> str:
        """The innermost crate directory that holds path, as a decision's crate is."""
        if self._inventory_source is style_config.ReaderSource.RUST:
            if path in self._crate_owners:
                return self._crate_owners[path]
            return _inventory_owner(self.crate_dirs, path)
        return next((directory for directory in self.crate_dirs if _under(path, directory)), ".")


def _git_bytes(repo: Path, *arguments: str, input: bytes = b"",
               answers: GitExitAnswers = SUCCESS_ONLY) -> subprocess.CompletedProcess[bytes]:
    return run_git(("git", "-C", str(repo), *arguments), input=input, answers=answers)


def _git(repo: Path, *arguments: str) -> str:
    return _git_bytes(repo, *arguments).stdout.decode().rstrip("\n")


def _git_grep(repo: Path, *arguments: str) -> bytes:
    """Accept search results and warnings, but reject unreadable blobs after no match."""
    result = _git_bytes(repo, "grep", *arguments, answers=GitExitAnswers(frozenset({0, 1})))
    if result.returncode == 1 and re.search(rb"(?m)^error: .+: unable to read [0-9a-f]{40,64}\r?$", result.stderr):
        raise GitReadFailed(("git", "-C", str(repo), "grep", *arguments), result.returncode,
                            result.stderr.decode(errors="replace"))
    return result.stdout


def _git_words(repo: Path, blob: str) -> frozenset[str]:
    """Read the words that Git recognizes in the current search locale."""
    return frozenset(_git_grep(
        repo, "--no-line-number", "--no-column", "--no-color", "--no-heading", "--no-break",
        "-a", "-h", "-o", "-E", "-e", "[[:alnum:]_]+", blob).decode(errors="replace").splitlines())


@contextmanager
def _reader_prerequisite() -> Generator[None]:
    """Report reader failures through the existing prerequisite refusal."""
    try:
        yield
    except style_reader.ReaderError as error:
        raise CheckCouldNotRun(f"style reader: {error}") from error


def _ticket_operation[**P, T](operation: str) -> Callable[[Callable[Concatenate[Ledger, str, P], T]], Callable[Concatenate[Ledger, str, P], T]]:
    """The public operation owns the refusal; nested operations retain its context."""
    def decorate(method: Callable[Concatenate[Ledger, str, P], T]) -> Callable[Concatenate[Ledger, str, P], T]:
        @wraps(method)
        def run(ledger: Ledger, id: str, *args: P.args, **kwargs: P.kwargs) -> T:
            with ledger.git_operation(f"ticket {id} {operation}"):
                return method(ledger, id, *args, **kwargs)
        return run
    return decorate


def pushed_branch_point_tip(repo: Path, branch_point: str) -> str:
    branch = branch_point.removeprefix("refs/heads/")
    if "origin" in _git(repo, "remote").splitlines():
        ref = f"refs/remotes/origin/{branch}"
        try:
            return _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
        except GitReadFailed as error:
            # Preserve the actionable diagnosis and the same typed read failure, including its Git details.
            error.args = (f"origin exists but pushed branch point {ref} cannot be resolved; fetch origin first",)
            raise
        except LedgerError as error:
            raise LedgerError(f"origin exists but pushed branch point {ref} cannot be resolved; fetch origin first") from error
    return _git(repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")


def _under(path: str, directory: str) -> bool:
    return directory == "." or path == directory or path.startswith(directory.rstrip("/") + "/")


def _table(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item for item in cast(list[object], value) if isinstance(item, str))


@lru_cache(maxsize=1)
def _inventory_writer() -> style_reader.TicketWriter:
    """Use a separate connection for Git inventories that have no ledger."""
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        return style_reader.TicketWriter(connection)
    except BaseException:
        connection.close()
        raise


@lru_cache(maxsize=8192)
def _inventory_owner(directories: tuple[str, ...], path: str) -> str:
    return text(_decision(_inventory_writer(), "rule-tree-owner", directories, path))


def _table_items(data: dict[str, object]) -> Iterator[tuple[str, object]]:
    for key, value in data.items():
        if isinstance(value, dict):
            yield from _table_items(cast(dict[str, object], value))
        else:
            yield key, value


def _inventory_table(data: dict[str, object]) -> dict[str, object]:
    """Use null for TOML dates and floats in the JSON request."""
    def encode(value: object) -> object:
        if isinstance(value, dict):
            return _inventory_table(cast(dict[str, object], value))
        if isinstance(value, list):
            return [encode(item) for item in cast(list[object], value)]
        return value if isinstance(value, (str, bool, int)) else None

    return {key: encode(value) for key, value in data.items()}


def _ignored_paths(data: dict[str, object]) -> tuple[str, ...]:
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        items = list(_table_items(_inventory_table(data)))
        return tuple(cast(list[str], _decision(_inventory_writer(), "rule-tree-ignore", items)))
    paths: list[str] = []
    for key, value in data.items():
        if key in ("ignore", "ignored", "exclude", "excludes", "ignored_paths", "ignore_paths"):
            paths.extend(_strings(value))
        if isinstance(value, dict):
            paths.extend(_ignored_paths(cast(dict[str, object], value)))
    return tuple(paths)


def _is_ignored(path: str, patterns: tuple[str, ...]) -> bool:
    return _python_ignored(path, patterns)


def _python_ignored(path: str, patterns: tuple[str, ...]) -> bool:
    if "vendor" in PurePosixPath(path).parts[:-1]:
        return True
    return any(
        _under(path, pattern.rstrip("/")) or fnmatch.fnmatchcase(path, pattern)
        or (pattern.startswith("**/") and fnmatch.fnmatchcase(path, pattern[3:]))
        for pattern in patterns
    )


@dataclass(frozen=True)
class ConfiguredReader:
    """A caller without a ledger resolves the reader source from configuration."""


CONFIGURED_READER = ConfiguredReader()


def tree_entries(repo: Path, revision: str, *,
                 reader_source: style_config.ReaderSource | ConfiguredReader = CONFIGURED_READER) -> dict[str, TreeEntry]:
    """Read the complete inventory with the caller's resolved reader or the configured reader."""
    if isinstance(reader_source, ConfiguredReader):
        reader_source = style_config.refill_reader()
    if reader_source == style_config.ReaderSource.RUST:
        object_id = _git(repo, "rev-parse", "--verify", "--end-of-options", revision)
        with _reader_prerequisite():
            inventory = style_reader.read_trees(repo, (object_id,))[object_id]
        return {path: entry for path, entry in inventory.entries.items() if entry.kind != "tree"}
    return parse_tree_listing(_git(repo, "ls-tree", "-rz", "--full-tree", revision))


TIP_CONFIG_PATHS = (".claude/config/berth.toml", "rustfmt.toml", ".rustfmt.toml")


def _tip_input_blobs(blobs: dict[str, str]) -> dict[str, str]:
    """Select every blob read to construct a repository tip."""
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        selected = cast(list[str], _decision(_inventory_writer(), "rule-tree-inputs", list(blobs)))
        return {path: blobs[path] for path in selected}
    return {path: blob for path, blob in blobs.items()
            if PurePosixPath(path).name == "Cargo.toml" or path in TIP_CONFIG_PATHS}


def _check_ref_format(repo: Path, name: str) -> None:
    _ = _git(repo, "check-ref-format", name)


@lru_cache(maxsize=16)
def _read_tip(repo: Path, commit: str) -> RepositoryTip:
    """A full commit name fixes its tip, so one process reads each tip once."""
    return _tip(repo, commit, reader_source=style_config.ReaderSource.PYTHON)


def _inventory_members(contents: dict[str, str], blobs: dict[str, str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    writer = _inventory_writer()
    tables: dict[str, dict[str, object]] = {}
    while True:
        plan = json_object(_decision(writer, "rule-tree-members", list(contents), tables))
        if "read" not in plan:
            break
        for path in cast(list[str], plan["read"]):
            tables[path] = _inventory_table(_table(tomllib.loads(contents[path])))
    patterns: list[str] = []
    for path in cast(list[str], plan["configs"]):
        patterns.extend(_ignored_paths(_table(tomllib.loads(contents[path]))))
    files = cast(list[str], _decision(writer, "rule-tree-files", list(blobs), patterns))
    return tuple(cast(list[str], plan["directories"])), tuple(files)


def _tip(repo: Path, commit: str, *,
         reader_source: style_config.ReaderSource | ConfiguredReader = CONFIGURED_READER) -> RepositoryTip:
    """Read a tip with the caller's resolved reader or the configured reader."""
    if isinstance(reader_source, ConfiguredReader):
        reader_source = style_config.refill_reader()
    command = ("git", "-C", str(repo), "rev-parse", "--end-of-options",
               f"{commit}^{{commit}}", f"{commit}^{{tree}}")
    reply = run_git(command).stdout.decode(errors="replace").splitlines()
    if (len(reply) != 3 or reply[0] != "--end-of-options"
            or any(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", object_id) is None for object_id in reply[1:])):
        raise GitReadFailed(command, 0, f"{commit}: invalid Git response")
    commit, tree = reply[1:]
    if reader_source == style_config.ReaderSource.RUST:
        with _reader_prerequisite():
            inventory = style_reader.read_trees(repo, (commit,))[commit].entries
    else:
        inventory = parse_tree_listing(_git(repo, "ls-tree", "-rzt", "--full-tree", commit))
    entries = {path: entry for path, entry in inventory.items() if entry.kind != "tree"}
    blobs = {path: entry.object for path, entry in entries.items() if entry.kind == "blob"}
    inputs = _tip_input_blobs(blobs)
    contents = {path: content.decode(errors="replace") for path, content in blob_contents(repo, inputs)}
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        directories, files = _inventory_members(contents, blobs)
    else:
        manifests = {path: text for path, text in contents.items() if PurePosixPath(path).name == "Cargo.toml"}
        directories = tuple(member.directory for member in rule_catalog.workspace_members(manifests))
        ignored: list[str] = []
        for config in TIP_CONFIG_PATHS:
            if config in blobs:
                ignored.extend(_ignored_paths(_table(tomllib.loads(contents[config]))))
        files = tuple(sorted(path for path in blobs if path.endswith(".rs") and not _python_ignored(path, tuple(ignored))))
    read_objects = (commit, tree, *(sys.intern(entry.object) for entry in inventory.values() if entry.kind == "tree"),
                    *(sys.intern(blob) for blob in inputs.values()))
    return RepositoryTip(commit, tree, blobs, directories, files, entries, read_objects)


def _inputs(tip: RepositoryTip, scope: CellInputScope, path: str) -> dict[str, TreeEntry]:
    """The tree entries a cell's fingerprint covers, by path; a crate scope covers its whole directory tree."""
    if scope in (CellInputScope.MODULE, CellInputScope.FILE) and path not in tip.blobs:
        raise LedgerError(f"{path}: no file at {tip.commit}")
    if scope == CellInputScope.MODULE:
        directory = PurePosixPath(path).parent
        parent_module = directory.as_posix() + ".rs"
        return {name: entry for name, entry in tip.entries.items()
                if name.endswith(".rs") and (PurePosixPath(name).parent == directory or name == parent_module)}
    if scope == CellInputScope.MANIFEST:
        paths = {"Cargo.toml", *(str(PurePosixPath(directory) / "Cargo.toml") for directory in tip.crate_dirs)}
        return {name: entry for name, entry in tip.entries.items() if name in paths}
    if scope == CellInputScope.CRATE:
        directory = tip.crate(path)
        if directory == ".":
            return {name: entry for name, entry in tip.entries.items() if tip.crate(name) == "."}
        return {name: entry for name, entry in tip.entries.items() if _under(name, directory)}
    return {path: tip.entries[path]}


def _input_key(tip: RepositoryTip, scope: CellInputScope, path: str) -> tuple[str, CellInputScope, str]:
    """Cells with the same inputs share a key: a crate scope by its crate, the manifest scope once per commit."""
    return tip.commit, scope, tip.crate(path) if scope == "crate" else "." if scope == "manifest" else path


def _inputs_hash(inputs: dict[str, TreeEntry]) -> str:
    """SHA-256 over the sorted (path, blob) pairs; a submodule entry is not part of it."""
    pairs = sorted((name, entry.object) for name, entry in inputs.items() if entry.kind == "blob")
    return hashlib.sha256(json.dumps(pairs, separators=(",", ":")).encode()).hexdigest()


def _finding_id(fields: tuple[str | int, ...]) -> str:
    """The first 16 hex digits of SHA-256 over the fields of a held finding."""
    return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()[:16]


def _fingerprint(repo: Path, tip: RepositoryTip, scope: CellInputScope, path: str) -> str:
    if scope == CellInputScope.CRATE and tip.crate(path) != ".":
        return _git(repo, "rev-parse", f"{tip.commit}:{tip.crate(path)}")
    inputs = _inputs(tip, scope, path)
    return inputs[path].object if scope == CellInputScope.FILE else _inputs_hash(inputs)


@dataclass(frozen=True)
class RustCode:
    """The digest of code tokens and inner docs at their code positions."""

    digest: bytes


@dataclass(frozen=True)
class NotTokenized:
    """The file is not UTF-8, or the tokenizer cannot read all of it."""


NOT_TOKENIZED = NotTokenized()


def _rust_code(content: bytes) -> RustCode | NotTokenized:
    try:
        text = content.decode()
    except UnicodeDecodeError:
        return NOT_TOKENIZED
    try:
        spans = declarations.source_spans(text)
    except style_footprint.UnreadableTokenSpans:
        return NOT_TOKENIZED
    code = tuple(span.token for span in spans)
    # Only whitespace and comments lie between two code tokens, so each gap holds the comments at one code position.
    gaps = (text[start:end] for start, end in zip((0, *(span.end for span in spans)), (*(span.start for span in spans), len(text))))
    # Module docs count toward a facade (when-to-split-a-module.md), so `//!` and `/*!` text is read as code.
    docs = tuple((position, doc) for position, gap in enumerate(gaps)
                 for doc in style_footprint.documented_text(gap) if doc.startswith(("//!", "/*!")))
    identity = (tuple((token.value, token.kind) for token in code), docs)
    return RustCode(hashlib.sha256(json.dumps(identity, separators=(",", ":"), ensure_ascii=True).encode()).digest())


def _read_rust_code(repo: Path, blob: str) -> RustCode | NotTokenized:
    """Request only the code identity used to compare comments."""
    with _reader_prerequisite():
        code = style_reader.read_code_identity(repo, blob)
    if isinstance(code, style_reader.CodeIdentity):
        return RustCode(code.digest)
    if code.reason == style_reader.UnreadableReason.MISSING_BLOB:
        raise CheckCouldNotRun(f"reader blob {blob}: {code.reason.value}")
    return NOT_TOKENIZED


def _only_comments_changed(before: dict[str, TreeEntry], after: dict[str, TreeEntry],
                           code: Callable[[str], RustCode | NotTokenized]) -> bool:
    """Whether two input sets hold the same paths and each changed entry is a Rust file with the same code and inner docs.

    code reads a blob. A changed mode, a changed submodule, a changed file that is not Rust or does not tokenize, and
    a fingerprint change with no changed entry do not match.
    """
    changed = tuple(name for name, entry in before.items() if after.get(name) != entry)
    if before.keys() != after.keys() or not changed:
        return False
    return all(name.endswith(".rs") and before[name].mode == after[name].mode and before[name].mode in REGULAR_FILE_MODES
               and isinstance(old := code(before[name].object), RustCode) and old == code(after[name].object)
               for name in changed)


def _read_files(serialized: str) -> ReadFiles | NoReadFiles:
    if serialized == "null":
        return NO_READ_FILES
    return ReadFiles(tuple(cast(list[str], json.loads(serialized))))


def _read_inputs(tip: RepositoryTip, path: str, reads: ReadFiles) -> dict[str, TreeEntry]:
    inputs: dict[str, TreeEntry] = {}
    for name in sorted({path, *reads.paths}):
        if name not in tip.blobs:
            raise LedgerError(f"{name}: no file at {tip.commit}")
        inputs[name] = tip.entries[name]
    return inputs


def _read_fingerprint(tip: RepositoryTip, path: str, reads: ReadFiles) -> str:
    return _inputs_hash(_read_inputs(tip, path, reads))


def _config_hash(repo: Path, tip: RepositoryTip, tool: LintTool) -> str:
    names = {
        "clippy": ("clippy.toml", ".clippy.toml"),
        "rustfmt": ("rustfmt.toml", ".rustfmt.toml"),
        "mend": ("mend.toml", ".mend.toml"),
    }[tool]
    manifests = {path: blob for path, blob in tip.blobs.items()
                 if PurePosixPath(path).name == "Cargo.toml" and tool in ("clippy", "mend")}
    contents = dict(blob_contents(repo, manifests)) if manifests else {}
    inputs: list[tuple[str, str]] = []
    for path, blob in sorted(tip.blobs.items()):
        if PurePosixPath(path).name in names or (tool == "mend" and path == ".cargo/mend.toml"):
            inputs.append((path, blob))
        if PurePosixPath(path).name == "Cargo.toml" and tool in ("clippy", "mend"):
            data = _table(tomllib.loads(contents[path].decode()))
            lints = _table(data.get("workspace")).get("lints")
            mend = _table(_table(data.get("package")).get("metadata")).get("mend")
            inputs.append((path, json.dumps({"lints": lints, "mend": mend if tool == "mend" else None}, sort_keys=True)))
    if tool == "mend":
        config_root = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
        global_config = config_root / "cargo-mend" / "config.toml"
        if global_config.is_file():
            inputs.append(("global:cargo-mend/config.toml", hashlib.sha256(global_config.read_bytes()).hexdigest()))
    return hashlib.sha256(json.dumps(inputs, separators=(",", ":")).encode()).hexdigest()


def legacy_built_at_sql(finding: str = "held_findings") -> str:
    """The build time of a built finding before schema 25, using its SQL table name or alias."""
    return (f"COALESCE((SELECT updated_at FROM tickets WHERE id={finding}.build_ticket "
            + f"AND state='merged'), {finding}.updated_at)")


def _judgment_version_triggers() -> str:
    """Version each source mutation and mark its existing cell subscribers.

    `+consumer_table` keeps SQLite off the primary key, whose `consumer_table` prefix scans every subscriber of the
    table; each source term then reads `refill_dependency_sources`. A cell's own rule and path name its judgment cell
    and its rule generation, so those subscribers are read from `refill_cell_paths`, not from dependency rows.
    """
    sources = (
        ("judgments", "id", "judgments"),
        ("rule_generations", "rule", "rule_generations"),
        ("invalidated_held_judgments", "judgment_id", "judgments"),
        ("held_cell_corrections", "judgment_id", "judgments"),
        ("lint_runs", "id", "lint_runs"),
        ("sync", "id", "sync"),
    )
    statements: list[str] = []
    for table, primary_key, dependency in sources:
        statements.append(f"INSERT OR IGNORE INTO refill_tables VALUES ('{table}',0,0);")
        for event, references in (("INSERT", ("NEW",)), ("UPDATE", ("OLD", "NEW")), ("DELETE", ("OLD",))):
            body = [f"UPDATE refill_tables SET version=version+1 WHERE source_table='{table}';"]
            for reference in references:
                key = f"cast({reference}.{primary_key} AS TEXT)"
                present = int(reference == "NEW")
                body.append(
                    "INSERT INTO refill_rows "
                    + f"SELECT '{table}',{key},version,{present} FROM refill_tables WHERE source_table='{table}' "
                    + "ON CONFLICT(source_table,source_key) DO UPDATE SET version=excluded.version,present=excluded.present;")
                if table == "rule_generations":
                    body.append("UPDATE refill_cells SET dirty_version=dirty_version+1 "
                                + f"WHERE rule IN ({reference}.rule,{reference}.rule||'{UNCOVERED_SUFFIX}');")
                    continue
                if table == "judgments":
                    body.append("UPDATE refill_cells SET dirty_version=dirty_version+1 "
                                + f"WHERE rule={reference}.rule AND path={reference}.path;")
                match = f"(source_kind='{dependency}' AND source_key={key})"
                if table == "lint_runs":
                    match += f" OR (source_kind='lint_tool' AND source_key={reference}.tool)"
                body.append(
                    "UPDATE refill_cells SET dirty_version=dirty_version+1 WHERE consumer_key IN "
                    + f"(SELECT consumer_key FROM refill_dependencies WHERE +consumer_table='refill_cells' AND ({match}));")
            statements.append(
                f"CREATE TRIGGER IF NOT EXISTS refill_{table}_{event.lower()} AFTER {event} ON {table} BEGIN "
                + " ".join(body) + " END;")
    return "\n".join(statements)


def _finding_version_triggers() -> str:
    """Version finding sources and invalidate old and new membership subscribers.

    Each lookup reads `refill_dependency_sources`, as in `_judgment_version_triggers`.
    """
    sources = (
        ("held_findings", ("finding_id",)), ("tickets", ("id",)),
        ("rule_texts", ("blob",)), ("finding_needs", ("finding_id", "path")),
        ("rename_dispositions", ("finding_id",)), ("rename_outer_binding_blocks", ("finding_id",)),
        ("rule_body_withdrawals", ("finding_id",)), ("ticket_proposals", ("ticket", "proposal")),
        ("ticket_predecessors", ("ticket", "predecessor")), ("ticket_yields", ("ticket", "path")),
        ("ticket_widened_paths", ("ticket", "path")), ("ticket_batch_owners", ("ticket",)),
    )
    statements = [_finding_row_version_triggers(sources)]
    for table, column in (("judgments", "rule"), ("rule_generations", "rule"),
                          ("invalidated_held_judgments", "judgment_id"), ("held_cell_corrections", "judgment_id")):
        for event, references in (("INSERT", ("NEW",)), ("UPDATE", ("OLD", "NEW")), ("DELETE", ("OLD",))):
            body: list[str] = []
            for reference in references:
                rule = f"{reference}.{column}" if column == "rule" else f"(SELECT rule FROM judgments WHERE id={reference}.{column})"
                body.append("UPDATE refill_findings SET dirty_version=dirty_version+1 WHERE consumer_key IN "
                            + "(SELECT consumer_key FROM refill_dependencies WHERE +consumer_table='refill_findings' "
                            + f"AND source_kind='judgment_rule' AND source_key={rule});")
            statements.append(f"CREATE TRIGGER IF NOT EXISTS refill_finding_{table}_{event.lower()} AFTER {event} ON {table} BEGIN "
                              + " ".join(body) + " END;")
    statements.append(
        "CREATE TRIGGER IF NOT EXISTS refill_built_endpoint_dirty AFTER UPDATE OF dirty_version ON refill_findings "
        + "WHEN NEW.view='built' AND NEW.dirty_version<>OLD.dirty_version BEGIN "
        + "UPDATE refill_findings SET dirty_version=dirty_version+1 WHERE catalog=NEW.catalog AND consumer_key IN "
        + "(SELECT consumer_key FROM refill_dependencies WHERE +consumer_table='refill_findings' "
        + "AND source_kind='built_membership'); END;")
    return "\n".join(statements)


def _finding_row_version_triggers(sources: Iterable[tuple[str, tuple[str, ...]]]) -> str:
    statements: list[str] = []
    for table, columns in sources:
        statements.append(f"INSERT OR IGNORE INTO refill_tables VALUES ('{table}',0,0);")
        for event, references in (("INSERT", ("NEW",)), ("UPDATE", ("OLD", "NEW")), ("DELETE", ("OLD",))):
            body = [f"UPDATE refill_tables SET version=version+1 WHERE source_table='{table}';"]
            for reference in references:
                key = (f"cast({reference}.{columns[0]} AS TEXT)" if len(columns) == 1 else
                       "json_array(" + ",".join(f"{reference}.{column}" for column in columns) + ")")
                body.append(f"INSERT INTO refill_rows SELECT '{table}',{key},version,{int(reference == 'NEW')} "
                            + f"FROM refill_tables WHERE source_table='{table}' ON CONFLICT(source_table,source_key) "
                            + "DO UPDATE SET version=excluded.version,present=excluded.present;")
                match = f"(source_kind='{table}' AND source_key={key}) OR (source_kind='finding_table' AND source_key='{table}')"
                if table == "held_findings":
                    match += f" OR (source_kind='built_membership' AND {reference}.state='built')"
                if table.startswith("ticket_"):
                    match += f" OR (source_kind='tickets' AND source_key={reference}.ticket)"
                if "finding_id" in columns:
                    match += f" OR (source_kind='held_findings' AND source_key={reference}.finding_id)"
                if table in ("finding_needs", "blocked_finding_needs"):
                    match += f" OR (source_kind='finding_needs_membership' AND source_key={reference}.finding_id)"
                body.append("UPDATE refill_findings SET dirty_version=dirty_version+1 WHERE consumer_key IN "
                            + "(SELECT consumer_key FROM refill_dependencies WHERE +consumer_table='refill_findings' AND ("
                            + match + "));")
            statements.append(f"CREATE TRIGGER IF NOT EXISTS refill_{table}_{event.lower()} AFTER {event} ON {table} BEGIN "
                              + " ".join(body) + " END;")
    return "\n".join(statements)


def _replaced_triggers(statements: str) -> str:
    """Drop each trigger that statements create, then create it again with its current text."""
    names = (match.group(1) for match in re.finditer(r"CREATE TRIGGER IF NOT EXISTS (\w+)", statements))
    return "".join(f"DROP TRIGGER IF EXISTS {name};" for name in names) + "\n" + statements + "\n"


# The tables whose rows `cargo style` never reads: the Python refill memo and the schema version.
LEDGER_REVISION_EXEMPT_PREFIX = "refill_"
LEDGER_REVISION_EXEMPT_TABLES = ("schema_version", "ledger_revision")
# A random non-negative 63-bit value; `cargo style` reads it as an unsigned integer.
LEDGER_REVISION_VALUE = "(random() & 9223372036854775807)"
# Every other table at schema 52. A table added later adds its triggers in its own migration.
LEDGER_REVISION_TABLES = (
    "blocked_finding_needs", "bulk_refusals", "bulk_workspace_tickets", "finding_needs", "fold_withdrawals",
    "handoffs", "held_cell_corrections", "held_findings", "invalidated_held_judgments", "judgments", "lint_runs",
    "listed_rules", "listed_sites", "processed_tips", "reconciliation", "rename_dispositions",
    "rename_gate_refusals", "rename_outer_binding_blocks", "rule_body_withdrawals", "rule_candidates",
    "rule_generations", "rule_texts", "sync", "sync_waits", "ticket_batch_owners", "ticket_counter",
    "ticket_finding_yields", "ticket_predecessors", "ticket_proposals", "ticket_publications",
    "ticket_reservations", "ticket_widened_paths", "ticket_yields", "tickets",
)


def _ledger_revision_triggers(tables: Iterable[str]) -> str:
    """Give the stored ledger version a new random value on each insert, update and delete.

    `cargo style` keys its stored summaries by this version, so every writer must change it. A random
    value, not a count, also changes when a ledger is replaced by an older copy and written again.
    """
    return "\n".join(
        f"CREATE TRIGGER IF NOT EXISTS ledger_revision_{table}_{event.lower()} AFTER {event} ON {table} BEGIN "
        + f"UPDATE ledger_revision SET revision={LEDGER_REVISION_VALUE} WHERE id=1; END;"
        for table in tables for event in ("INSERT", "UPDATE", "DELETE"))


ADD_CELL_TIP_READS = "ALTER TABLE refill_cells ADD COLUMN tip_reads TEXT NOT NULL DEFAULT '';"

MIGRATIONS = {
    1: """
        CREATE TABLE judgments (
            id INTEGER PRIMARY KEY,
            rule TEXT NOT NULL, rule_blob TEXT NOT NULL, input_scope TEXT NOT NULL,
            input_fingerprint TEXT NOT NULL, path TEXT NOT NULL, "commit" TEXT NOT NULL,
            verdict TEXT NOT NULL, verdict_detail TEXT NOT NULL,
            ticket TEXT NOT NULL, worker TEXT NOT NULL, recorded_at TEXT NOT NULL,
            branch TEXT NOT NULL,
            UNIQUE(rule, path, "commit", rule_blob, input_scope, input_fingerprint, ticket, worker)
        );
        CREATE INDEX judgments_cell ON judgments(rule, path);
        CREATE TABLE lint_runs (
            id INTEGER PRIMARY KEY, tip TEXT NOT NULL, tree TEXT NOT NULL,
            tool TEXT NOT NULL, scope TEXT NOT NULL, config_hash TEXT NOT NULL,
            passed INTEGER NOT NULL, diagnostics_json TEXT NOT NULL,
            rule_blobs_json TEXT NOT NULL,
            UNIQUE(tree, tool, scope, config_hash)
        );
        CREATE TABLE sync (id INTEGER PRIMARY KEY CHECK(id = 1), tip TEXT NOT NULL);
    """,
    2: """
        ALTER TABLE judgments DROP COLUMN branch;
        ALTER TABLE sync ADD COLUMN style_branch TEXT NOT NULL DEFAULT '';
    """,
    3: """
        CREATE TABLE listed_rules (
            rule TEXT NOT NULL, rule_blob TEXT NOT NULL, tip TEXT NOT NULL,
            PRIMARY KEY(rule, rule_blob, tip)
        );
        CREATE TABLE listed_sites (
            rule TEXT NOT NULL, rule_blob TEXT NOT NULL, tip TEXT NOT NULL,
            path TEXT NOT NULL, line INTEGER NOT NULL, text TEXT NOT NULL,
            PRIMARY KEY(rule, rule_blob, tip, path, line, text),
            FOREIGN KEY(rule, rule_blob, tip) REFERENCES listed_rules(rule, rule_blob, tip) ON DELETE CASCADE
        );
    """,
    4: """
        ALTER TABLE sync ADD COLUMN synced_at TEXT NOT NULL DEFAULT '';
        UPDATE sync SET synced_at=strftime('%Y-%m-%dT%H:%M:%f+00:00','now');
        CREATE TABLE tickets (
            id TEXT PRIMARY KEY, unit TEXT NOT NULL, kind TEXT NOT NULL, family TEXT NOT NULL,
            rule TEXT NOT NULL, crate TEXT NOT NULL, files TEXT NOT NULL, sites TEXT NOT NULL,
            rules TEXT NOT NULL, rule_blobs TEXT NOT NULL, state TEXT NOT NULL,
            branch TEXT NOT NULL, checkpoint TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE UNIQUE INDEX tickets_one_open ON tickets(unit) WHERE state IN ('assigned','checkpointed');
        CREATE TABLE handoffs (
            checkpoint TEXT PRIMARY KEY, state TEXT NOT NULL, merge_commit TEXT NOT NULL,
            sent_to TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE processed_tips (tip TEXT PRIMARY KEY, processed_at TEXT NOT NULL);
        CREATE TABLE held_findings (
            finding_id TEXT PRIMARY KEY, rule TEXT NOT NULL, path TEXT NOT NULL, line INTEGER NOT NULL,
            text TEXT NOT NULL, kind TEXT NOT NULL, before TEXT NOT NULL, after TEXT NOT NULL,
            rule_blob TEXT NOT NULL, ticket TEXT NOT NULL, state TEXT NOT NULL, proposal TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE reconciliation (id INTEGER PRIMARY KEY CHECK(id=1), branch_point TEXT NOT NULL);
    """,
    5: """
        CREATE TABLE rule_texts (blob TEXT PRIMARY KEY, text BLOB NOT NULL);
        ALTER TABLE tickets ADD COLUMN base TEXT NOT NULL DEFAULT '';
    """,
    6: """
        ALTER TABLE tickets ADD COLUMN proposal TEXT NOT NULL DEFAULT '';
    """,
    7: """
        CREATE TABLE sync_waits (unit TEXT PRIMARY KEY, since TEXT NOT NULL, token TEXT NOT NULL);
    """,
    8: """
        CREATE TABLE ticket_yields (
            ticket TEXT NOT NULL, path TEXT NOT NULL, recorded_at TEXT NOT NULL,
            PRIMARY KEY(ticket, path)
        );
    """,
    9: "ALTER TABLE tickets ADD COLUMN cells TEXT NOT NULL DEFAULT '[]';",
    10: "ALTER TABLE judgments ADD COLUMN declared_scope TEXT NOT NULL DEFAULT 'rule';",
    11: """
        ALTER TABLE held_findings ADD COLUMN build_ticket TEXT NOT NULL DEFAULT '';
        ALTER TABLE tickets ADD COLUMN finding_ids TEXT NOT NULL DEFAULT '[]';
        CREATE TABLE rule_candidates (
            ticket TEXT NOT NULL, unit TEXT NOT NULL, path TEXT NOT NULL, line INTEGER NOT NULL,
            idea TEXT NOT NULL, created_at TEXT NOT NULL,
            PRIMARY KEY(ticket, path, line, idea)
        );
    """,
    # The old issue a migration moved the finding from, so a rerun credits it to that issue.
    12: "ALTER TABLE held_findings ADD COLUMN moved_from TEXT NOT NULL DEFAULT '';",
    # The judgment whose exception under a newer rule text withdrew the finding; 0 while it is not withdrawn.
    13: "ALTER TABLE held_findings ADD COLUMN withdrawn_by INTEGER NOT NULL DEFAULT 0;",
    # The person who read the code for the built finding in place of the applied check; '' while none did.
    14: "ALTER TABLE held_findings ADD COLUMN person_read_by TEXT NOT NULL DEFAULT '';",
    # The qualified finding that a withdrawn bare rename duplicates; '' when no duplicate withdrew it.
    15: "ALTER TABLE held_findings ADD COLUMN duplicate_of TEXT NOT NULL DEFAULT '';",
    # The person who undid the finding's last waive; '' while none did.
    16: "ALTER TABLE held_findings ADD COLUMN unwaived_by TEXT NOT NULL DEFAULT '';",
    # Where the finding's declaration was before its last follow, and the synced commit of that follow; '' while it
    # never followed. The synced commit at which no file declared it any more; '' while one does.
    17: """
        ALTER TABLE held_findings ADD COLUMN followed_from TEXT NOT NULL DEFAULT '';
        ALTER TABLE held_findings ADD COLUMN followed_from_line INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE held_findings ADD COLUMN followed_at TEXT NOT NULL DEFAULT '';
        ALTER TABLE held_findings ADD COLUMN declaration_gone_at TEXT NOT NULL DEFAULT '';
    """,
    18: "ALTER TABLE judgments ADD COLUMN read_files TEXT NOT NULL DEFAULT 'null';",
    19: "ALTER TABLE held_findings ADD COLUMN waive_provenance TEXT NOT NULL DEFAULT 'unrecorded';",
    20: "ALTER TABLE held_findings ADD COLUMN waived_by TEXT NOT NULL DEFAULT '';",
    # A path that `style_plan.py widen` adds to an approved proposal ticket outside its findings, with the reason.
    21: """
        CREATE TABLE ticket_widened_paths (
            ticket TEXT NOT NULL, path TEXT NOT NULL, reason TEXT NOT NULL,
            widened_by TEXT NOT NULL, widened_at TEXT NOT NULL,
            PRIMARY KEY(ticket, path)
        );
    """,
    # The unit run folder and phase whose reservation record the ticket's checkpoint kept for its merge to release.
    22: """
        ALTER TABLE tickets ADD COLUMN reservation_session_dir TEXT NOT NULL DEFAULT '';
        ALTER TABLE tickets ADD COLUMN reservation_phase TEXT NOT NULL DEFAULT '';
    """,
    # Distinguish linted tips from the style branch's own hand-offs (style_sync.py own-handoff).
    23: """
        ALTER TABLE processed_tips ADD COLUMN reason TEXT NOT NULL DEFAULT 'linted';
    """,
    # Record each released finding and its refusal reason.
    24: """
        CREATE TABLE IF NOT EXISTS bulk_refusals (
            finding_id TEXT NOT NULL, ticket TEXT NOT NULL, reason TEXT NOT NULL, at TEXT NOT NULL,
            PRIMARY KEY(finding_id, ticket)
        );
    """,
    25: f"""
        CREATE TABLE refill_results (
            unit TEXT PRIMARY KEY, at TEXT NOT NULL, outcome TEXT NOT NULL,
            split_at TEXT NOT NULL DEFAULT '', ready INTEGER NOT NULL DEFAULT 0,
            changed INTEGER NOT NULL DEFAULT 0, structure INTEGER NOT NULL DEFAULT 0,
            other INTEGER NOT NULL DEFAULT 0
        );
        ALTER TABLE held_findings ADD COLUMN built_at TEXT NOT NULL DEFAULT '';
        UPDATE held_findings SET built_at={legacy_built_at_sql()} WHERE state='built';
    """,
    # Proposal tickets keep their original decisions; a workspace batch shares only its binding proof.
    26: """
        CREATE TABLE IF NOT EXISTS bulk_workspace_tickets (
            ticket TEXT PRIMARY KEY, batch TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS bulk_workspace_batch ON bulk_workspace_tickets(batch);
    """,
    # Permit one checkpointed predecessor and one successor; keep dependency rows across final states.
    27: """
        DROP INDEX IF EXISTS tickets_one_open;
        CREATE UNIQUE INDEX IF NOT EXISTS tickets_one_assigned ON tickets(unit) WHERE state='assigned';
        CREATE TABLE IF NOT EXISTS ticket_predecessors (
            ticket TEXT PRIMARY KEY, predecessor TEXT NOT NULL
        );
    """,
    # Claim ownership is immutable and independent of checkpoint proof sharing.
    28: """
        CREATE TABLE IF NOT EXISTS ticket_batch_owners (
            ticket TEXT PRIMARY KEY REFERENCES tickets(id), batch TEXT NOT NULL CHECK(batch <> '')
        );
    """,
    # Rule changes withdraw without inventing a judgment row or rewriting historical pins.
    29: """
        CREATE TABLE IF NOT EXISTS rule_body_withdrawals (
            finding_id TEXT PRIMARY KEY REFERENCES held_findings(finding_id), rule_blob TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS invalidated_held_judgments (
            judgment_id INTEGER PRIMARY KEY REFERENCES judgments(id), recorded_at TEXT NOT NULL
        );
        CREATE VIEW IF NOT EXISTS active_judgments AS SELECT j.* FROM judgments j WHERE NOT EXISTS (
            SELECT 1 FROM invalidated_held_judgments invalid
            WHERE invalid.judgment_id=j.id AND invalid.recorded_at=j.recorded_at
        );
    """,
    # Generations survive restoration and verdict updates. Removed rows remain deletion barriers.
    30: f"""
        ALTER TABLE judgments ADD COLUMN generation INTEGER NOT NULL DEFAULT 0;
        CREATE TABLE rule_generations (
            rule TEXT PRIMARY KEY, rule_blob TEXT NOT NULL, generation INTEGER NOT NULL
        );
        INSERT INTO rule_generations
            WITH normalized AS (
                SELECT {base_rule_sql('rule')} AS base_rule,rule_blob,recorded_at,id FROM judgments
            ), ranked AS (
                SELECT base_rule,rule_blob,
                    row_number() OVER (PARTITION BY base_rule ORDER BY recorded_at DESC,id DESC) AS rank
                FROM normalized
            ) SELECT base_rule,rule_blob,0 FROM ranked WHERE rank=1;
        UPDATE judgments SET generation=-1 WHERE verdict!='removed' AND {base_rule_sql('rule')} IN (
            SELECT {base_rule_sql('j.rule')} FROM judgments j JOIN invalidated_held_judgments invalid
            ON invalid.judgment_id=j.id AND invalid.recorded_at=j.recorded_at
        );
        DROP VIEW active_judgments;
        CREATE VIEW active_judgments AS SELECT j.* FROM judgments j
            LEFT JOIN rule_generations r ON r.rule={base_rule_sql('j.rule')}
            WHERE j.verdict='removed' OR j.generation=coalesce(r.generation,0);
    """,
    31: """
        CREATE TABLE IF NOT EXISTS ticket_proposals (
            ticket TEXT NOT NULL REFERENCES tickets(id), proposal TEXT NOT NULL,
            PRIMARY KEY(ticket, proposal)
        );
        INSERT OR IGNORE INTO ticket_proposals SELECT id,proposal FROM tickets WHERE kind='proposal';
    """,
    32: ("ALTER TABLE held_findings ADD COLUMN anchor_commit TEXT NOT NULL DEFAULT '';"
         "ALTER TABLE held_findings ADD COLUMN followed_from_commit TEXT NOT NULL DEFAULT '';"),
    34: """
        CREATE TABLE IF NOT EXISTS rename_dispositions (
            finding_id TEXT PRIMARY KEY, name TEXT NOT NULL, line INTEGER NOT NULL, text TEXT NOT NULL,
            kind TEXT NOT NULL, reason TEXT NOT NULL
        );
        INSERT OR IGNORE INTO rename_dispositions
            SELECT finding_id,name,line,text,'blocked','' FROM rename_outer_binding_blocks;
    """,
    35: """
        CREATE TABLE IF NOT EXISTS held_cell_corrections (
            judgment_id INTEGER PRIMARY KEY REFERENCES judgments(id), ticket TEXT NOT NULL,
            rule TEXT NOT NULL, path TEXT NOT NULL,
            old_outcome TEXT NOT NULL CHECK(old_outcome='clean'),
            new_outcome TEXT NOT NULL CHECK(new_outcome='held'),
            finding_ids TEXT NOT NULL, corrected_at TEXT NOT NULL
        );
    """,
    36: """
        CREATE TABLE ticket_counter (id INTEGER PRIMARY KEY CHECK(id=1), value INTEGER NOT NULL);
        INSERT INTO ticket_counter SELECT 1,coalesce(max(cast(id AS INTEGER)),0) FROM tickets
            WHERE id NOT GLOB '*[^0-9]*' AND id!='';
    """,
    # Assignment checks hold the write lock; batch tickets can share their showrunner.
    37: "DROP INDEX IF EXISTS tickets_one_assigned;",
    38: """
        ALTER TABLE ticket_predecessors RENAME TO ticket_predecessors_single;
        CREATE TABLE ticket_predecessors (
            ticket TEXT NOT NULL, predecessor TEXT NOT NULL, PRIMARY KEY(ticket, predecessor)
        );
        INSERT INTO ticket_predecessors SELECT ticket,predecessor FROM ticket_predecessors_single;
        DROP TABLE ticket_predecessors_single;
    """,
    33: """
        CREATE TABLE IF NOT EXISTS rename_outer_binding_blocks (
            finding_id TEXT PRIMARY KEY, name TEXT NOT NULL, line INTEGER NOT NULL, text TEXT NOT NULL
        );
    """,
    39: """
        CREATE TABLE IF NOT EXISTS finding_needs (
            finding_id TEXT NOT NULL, path TEXT NOT NULL, recorded_at TEXT NOT NULL,
            PRIMARY KEY(finding_id, path)
        );
    """,
    40: """
        CREATE TABLE IF NOT EXISTS refill_objects (
            object_store TEXT NOT NULL, object_id TEXT NOT NULL, reader_version INTEGER NOT NULL,
            fact_kind TEXT NOT NULL, fact_key TEXT NOT NULL, line_count INTEGER NOT NULL,
            PRIMARY KEY(object_store, object_id, reader_version, fact_kind, fact_key)
        );
    """,
    41: """
        CREATE TABLE refill_objects_candidates (
            object_store TEXT NOT NULL, object_id TEXT NOT NULL, reader_version INTEGER NOT NULL,
            fact_kind TEXT NOT NULL, fact_key TEXT NOT NULL, line_count INTEGER NOT NULL,
            fact_text TEXT NOT NULL DEFAULT '', entry_mode TEXT NOT NULL DEFAULT '',
            entry_kind TEXT NOT NULL DEFAULT '', entry_object TEXT NOT NULL DEFAULT '',
            declaration_name TEXT NOT NULL DEFAULT '', source_line INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(object_store, object_id, reader_version, fact_kind, fact_key)
        );
        INSERT INTO refill_objects_candidates(object_store,object_id,reader_version,fact_kind,fact_key,line_count)
            SELECT object_store,object_id,reader_version,fact_kind,fact_key,line_count
            FROM refill_objects WHERE fact_kind='line_count';
        DROP TABLE refill_objects;
        ALTER TABLE refill_objects_candidates RENAME TO refill_objects;
        CREATE TABLE IF NOT EXISTS refill_candidates (
            catalog TEXT NOT NULL, rule TEXT NOT NULL, partition TEXT NOT NULL,
            input_identity TEXT NOT NULL, generator_version INTEGER NOT NULL, sites TEXT NOT NULL,
            PRIMARY KEY(catalog, rule, partition)
        );
        CREATE TABLE IF NOT EXISTS refill_dependencies (
            consumer_table TEXT NOT NULL, consumer_key TEXT NOT NULL,
            source_kind TEXT NOT NULL, source_key TEXT NOT NULL, source_identity TEXT NOT NULL,
            PRIMARY KEY(consumer_table, consumer_key, source_kind, source_key)
        );
        DELETE FROM refill_candidates;
        DELETE FROM refill_dependencies;
        CREATE INDEX IF NOT EXISTS refill_dependency_sources ON refill_dependencies(source_kind, source_key);
        CREATE INDEX IF NOT EXISTS refill_object_declarations
            ON refill_objects(object_store, reader_version, fact_kind, declaration_name);
    """,
    42: """
        CREATE TABLE IF NOT EXISTS refill_tables (
            source_table TEXT PRIMARY KEY, version INTEGER NOT NULL, applied_version INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS refill_rows (
            source_table TEXT NOT NULL, source_key TEXT NOT NULL, version INTEGER NOT NULL, present INTEGER NOT NULL,
            PRIMARY KEY(source_table,source_key)
        );
        CREATE INDEX IF NOT EXISTS refill_changed_rows ON refill_rows(source_table,version);
        CREATE TABLE IF NOT EXISTS refill_inputs (
            object_store TEXT NOT NULL, input_kind TEXT NOT NULL, input_identity TEXT NOT NULL,
            comparator_version INTEGER NOT NULL, result TEXT NOT NULL,
            PRIMARY KEY(object_store,input_kind,input_identity,comparator_version)
        );
        CREATE TABLE IF NOT EXISTS refill_cells (
            consumer_key TEXT PRIMARY KEY, catalog TEXT NOT NULL, rule TEXT NOT NULL, path TEXT NOT NULL,
            view TEXT NOT NULL, input_identity TEXT NOT NULL, state TEXT NOT NULL, verdict TEXT NOT NULL,
            dirty_version INTEGER NOT NULL, objects TEXT NOT NULL,
            crate TEXT NOT NULL DEFAULT '', family TEXT, tier TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS refill_cell_domain ON refill_cells(catalog,view,rule,crate);
        CREATE VIEW IF NOT EXISTS refill_cell_counts AS
            SELECT catalog,view,rule,crate,family,state,count(*) AS cells,
                sum(state='current' AND verdict='held') AS held
            FROM refill_cells GROUP BY catalog,view,rule,crate,family,state;
        DELETE FROM refill_cells;
        DELETE FROM refill_dependencies WHERE consumer_table='refill_cells';
    """ + _judgment_version_triggers(),
    43: """
        CREATE TABLE IF NOT EXISTS refill_findings (
            consumer_key TEXT PRIMARY KEY, catalog TEXT NOT NULL, finding_id TEXT NOT NULL, view TEXT NOT NULL,
            input_identity TEXT NOT NULL, dirty_version INTEGER NOT NULL, result TEXT NOT NULL,
            objects TEXT NOT NULL, approvals TEXT NOT NULL, crate TEXT NOT NULL,
            old_name TEXT NOT NULL, new_name TEXT NOT NULL, owner TEXT NOT NULL, footprint TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS refill_finding_view ON refill_findings(catalog,view,finding_id);
        CREATE INDEX IF NOT EXISTS refill_rename_endpoints ON refill_findings(catalog,view,crate,old_name,new_name,owner);
        CREATE INDEX IF NOT EXISTS judgments_holder ON judgments(rule,ticket,recorded_at DESC,id DESC);
        CREATE INDEX IF NOT EXISTS finding_judging_ticket ON held_findings(ticket,finding_id);
    """ + _replaced_triggers(_judgment_version_triggers()) + _finding_version_triggers(),
    # When `held unfold-test-files` withdrew a whole test file move that kept none of its item findings. Each row is
    # written with its held_findings state change, so the held_findings triggers version it.
    44: "CREATE TABLE IF NOT EXISTS fold_withdrawals (finding_id TEXT PRIMARY KEY, unfolded_at TEXT NOT NULL);",
    # No trigger reads a git_object edge, and each consumer row keeps its objects, so the edges go.
    45: "DELETE FROM refill_dependencies WHERE source_kind='git_object';",
    # A cell's rule and path columns name its judgment cell and rule generation; no trigger reads its history, scope
    # membership or removal barrier rows, and its identity holds the tip, so those rows go.
    46: """
        CREATE INDEX IF NOT EXISTS refill_cell_paths ON refill_cells(rule,path);
        DELETE FROM refill_dependencies WHERE consumer_table='refill_cells'
            AND source_kind IN ('judgment_cell','rule_generations','scope_membership','history','removal_barriers');
    """ + _replaced_triggers(_judgment_version_triggers()),
    # Module ownership now keeps declarations without token indexes or inline module positions.
    47: "DELETE FROM refill_inputs WHERE input_kind='footprint_modules';",
    48: """
        CREATE TABLE IF NOT EXISTS ticket_finding_yields (
            ticket TEXT NOT NULL, finding_id TEXT NOT NULL, reason TEXT NOT NULL, recorded_at TEXT NOT NULL,
            PRIMARY KEY(ticket, finding_id)
        );
        DELETE FROM refill_dependencies WHERE consumer_table='refill_findings' AND consumer_key IN
            (SELECT consumer_key FROM refill_findings WHERE view LIKE 'footprint:%');
        DELETE FROM refill_findings WHERE view LIKE 'footprint:%';
    """,
    49: """
        CREATE TABLE IF NOT EXISTS ticket_reservations (
            ticket TEXT PRIMARY KEY, plan TEXT NOT NULL
        );
    """,
    50: """
        CREATE TABLE IF NOT EXISTS blocked_finding_needs (
            finding_id TEXT NOT NULL REFERENCES held_findings(finding_id) ON DELETE CASCADE,
            path TEXT NOT NULL,
            PRIMARY KEY(finding_id, path)
        );
    """ + _finding_row_version_triggers((("blocked_finding_needs", ("finding_id", "path")),)),
    51: """
        CREATE TABLE IF NOT EXISTS ticket_publications (
            ticket TEXT PRIMARY KEY REFERENCES ticket_reservations(ticket), branch TEXT NOT NULL UNIQUE,
            parent TEXT NOT NULL, candidate TEXT NOT NULL, index_paths TEXT NOT NULL,
            session_dir TEXT NOT NULL, phase TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS rename_gate_refusals (
            ticket TEXT NOT NULL, finding_id TEXT NOT NULL, reason TEXT NOT NULL,
            PRIMARY KEY(ticket, finding_id)
        );
    """,
    # The stored ledger version that keys the summaries of `cargo style`.
    52: """
        CREATE TABLE IF NOT EXISTS ledger_revision (
            id INTEGER PRIMARY KEY CHECK (id = 1), revision INTEGER NOT NULL
        );
    """ + f"INSERT OR IGNORE INTO ledger_revision VALUES (1, {LEDGER_REVISION_VALUE});\n"
        + _ledger_revision_triggers(LEDGER_REVISION_TABLES),
    # A finding row keeps the digest of its proof, and each proof is stored once (List 203).
    # A dirty mark then rewrites a small row, not its proof. The old rows are a memo, so the refill recalculates them.
    53: """
        CREATE TABLE IF NOT EXISTS refill_finding_results (
            digest TEXT PRIMARY KEY, result TEXT NOT NULL
        );
        DELETE FROM refill_dependencies WHERE consumer_table='refill_findings';
        DELETE FROM refill_findings;
        CREATE INDEX IF NOT EXISTS refill_finding_result ON refill_findings(result);
    """,
    54: ADD_CELL_TIP_READS + """
        CREATE TABLE IF NOT EXISTS refill_cell_ancestors (
            object_store TEXT NOT NULL, judgment_commit TEXT NOT NULL, witness TEXT NOT NULL,
            PRIMARY KEY(object_store,judgment_commit)
        );
    """,
}


def _file_blob(tip: RepositoryTip, path: str) -> str | Folder | MissingFile:
    if path in tip.blobs:
        return tip.blobs[path]
    return Folder() if any(name.startswith(path.rstrip("/") + "/") for name in tip.entries) else MissingFile()


class GitReadCache:
    """The trees and blob bytes read by one split scan."""

    def __init__(self, repo: Path) -> None:
        self.repo: Path = repo
        self.reader_source: style_config.ReaderSource = style_config.refill_reader()
        self.tips: dict[str, RepositoryTip] = {}
        self.contents: dict[str, bytes] = {}
        self.warmed: set[str] = set()

    def tip(self, commit: str) -> RepositoryTip:
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            commit = _git(self.repo, "rev-parse", "--verify", f"{commit}^{{commit}}")
        if commit not in self.tips:
            self.tips[commit] = (_tip(self.repo, commit, reader_source=self.reader_source) if self.reader_source == style_config.ReaderSource.RUST
                                 else _read_tip(self.repo, commit))
        return self.tips[commit]

    def read(self, commit: str, paths: Iterable[str]) -> None:
        tip = self.tip(commit)
        self.read_blobs(blob for path in paths if (blob := tip.blobs.get(path, "")))

    def read_blobs(self, blobs: Iterable[str]) -> None:
        """Read each immutable blob once, shared by file and site-proof reads."""
        unread = {blob: blob for blob in blobs if blob not in self.contents}
        if unread:
            self.contents.update(blob_contents(self.repo, unread))

    def warm(self, commit: str) -> None:
        """Read source and manifest bytes in one batch for the whole tree."""
        commit = self.tip(commit).commit
        if commit not in self.warmed:
            self.read(commit, (path for path in self.tip(commit).blobs if path.endswith((".rs", ".md", ".toml"))))
            self.warmed.add(commit)

    def blob(self, commit: str, path: str) -> str:
        try:
            return self.tip(commit).blobs.get(path, "")
        except GitReadFailed:
            raise
        except LedgerError:
            return ""

    def crate_directories(self, commit: str) -> tuple[str, ...]:
        return self.tip(commit).crate_dirs

    def file(self, commit: str, path: str) -> bytes | Folder | MissingFile:
        tip = self.tip(commit)
        blob = _file_blob(tip, path)
        if not isinstance(blob, str):
            return blob
        self.warm(tip.commit)
        self.read(tip.commit, (path,))
        return self.contents[blob]

    def text(self, commit: str, path: str) -> str:
        content = self.file(commit, path)
        return content.decode(errors="replace") if isinstance(content, bytes) else ""


@dataclass(frozen=True)
class NoGitReadCache:
    """Ordinary ledger operations use their existing read paths."""


_NO_GIT_READ_CACHE = NoGitReadCache()


@dataclass(frozen=True)
class UnloadedRuleCatalog:
    """Rule metadata is read on first use from the active execution checkout."""


class LedgerAccess(StrEnum):
    READ_WRITE = "read and migrate"
    READ_ONLY = "inspect without migration or writes"
    HELD_CORRECTION_PREVIEW = "preview clean-to-held correction without migration or writes"


def ticket_holder(reference: str, record: staff.StaffSnapshot) -> staff.StaffRow:
    """Resolve a ticket's fixed staff id without matching a name or current session."""
    row = record.by_id(staff.StaffId(reference))
    if row is None or row.kind not in ("unit", "showrunner"):
        raise LedgerError(f"{reference}: staff ticket ownership is unavailable")
    return row


def command_ticket_holder(reference: str, ledger: Ledger) -> staff.StaffRow:
    """Resolve a command name inside this ledger's style production."""
    record = ledger.staff_resolver().record
    row = record.by_id(staff.StaffId(reference))
    if row is not None:
        return ticket_holder(reference, record)
    from scripts.agents import remote

    context = record.by_worktree(remote.local_machine(), ledger.repo)
    if context is None:
        owner = ledger.bulk_holder()
    elif context.kind == "showrunner":
        owner = context
    else:
        owner = record.parent_of(context)
        if owner is None or owner.kind != "showrunner":
            raise LedgerError(f"{reference}: the command worktree's production ownership is unavailable")
    found = session_staff.unit_match(session_staff.UnitMember(owner.name, reference), record,
                                    parent=session_staff.RequiredParent(owner))
    if not isinstance(found, session_staff.MemberFound):
        raise LedgerError(f"{reference}: staff ticket ownership is unavailable under {owner.name}")
    return found.row


type HeldFindingRow = tuple[
    str, str, str, int, str, FindingKind, str, str, str, str, HeldStateName,
    str, str, int, str, str, str, str, int, str, str, str, str,
    str, str, int, str, str, str, str,
    int | Literal["body", "unfolded", "duplicate", "gone", "exception", "judged"], str,
]


@dataclass
class HeldFindingReads:
    """The ordered finding rows observed between ledger writes."""

    version: tuple[int, int, bool] = (-1, -1, False)
    rows: tuple[HeldFindingRow, ...] = ()
    findings: tuple[HeldFinding, ...] = ()
    footprints_prepared: bool = False


@dataclass(frozen=True)
class UnresolvedGitCommonDirectory:
    """The ledger must resolve the checkout's Git common directory."""


_UNRESOLVED_GIT_COMMON_DIRECTORY = UnresolvedGitCommonDirectory()


class TipFacts(StrEnum):
    PREPARE = "prepare"
    ON_DEMAND = "on demand"


def _requirements(writer: style_reader.TicketWriter) -> tuple[Path, dict[str, object]]:
    binary = style_reader.reader_binary(use="extension")
    build, = cast(tuple[str], writer.connection.execute("SELECT style_ticket_protocol('version')").fetchone())
    minimum = style_config.reader_minimum_version()
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", minimum):
        raise ValueError(f"invalid crate version {minimum!r}")
    return binary, {"protocol": style_config.reader_protocol(), "ticket": style_reader.TICKET_PROTOCOL,
                    "minimum": list(map(int, minimum.split("."))), "build": build}


def _reader_start_failure(command: tuple[str, ...], error: OSError | style_reader.ReaderError) -> GitReadFailed:
    return GitReadFailed(command, -1, str(error))


@contextmanager
def _ticket_session(writer: style_reader.TicketWriter) -> Generator[None]:
    """Report a start failure separately from errors that the reader returns."""
    command = ("cargo-style", "ticket-work")
    with ExitStack() as stack:
        try:
            checked = _requirements(writer)
            command = (str(checked[0]), "ticket-work")
            _ = stack.enter_context(_rule_request.session(checked))
        except (OSError, style_reader.ReaderError) as error:
            raise _reader_start_failure(command, error) from error
        yield


def _decision(writer: style_reader.TicketWriter, action: str, *inputs: object) -> object:
    row = cast(tuple[str], writer.connection.execute(
        "SELECT style_ticket_write(?,?)", ("decide-" + action, json.dumps(inputs))).fetchone())
    reply = cast(dict[str, object], json.loads(row[0]))
    if "refused" in reply:
        raise LedgerError(str(reply["refused"]))
    return reply["result"]


class Ledger:
    def __init__(self, repo: Path, database: Path, *, git_cache: GitReadCache | NoGitReadCache = _NO_GIT_READ_CACHE,
                 access: LedgerAccess = LedgerAccess.READ_WRITE,
                 resolver: session_staff.RowResolver | None = None,
                 common_directory: Path | UnresolvedGitCommonDirectory = _UNRESOLVED_GIT_COMMON_DIRECTORY) -> None:
        self.repo: Path = repo
        self._reader_source: style_config.ReaderSource = style_config.refill_reader()
        self._membership_source: style_config.ReaderSource = style_config.refill_membership()
        self._finding_source: style_config.ReaderSource = style_config.finding_source()
        self._ticket_source: style_config.ReaderSource = style_config.ticket_source()
        self._ticket_writer: style_reader.TicketWriter | None = None
        self._reader_word_class: style_reader.NameWordClass = style_reader.names_word_class(self._search_locale())
        self._maintain_judgments: bool = access == LedgerAccess.READ_WRITE
        self._maintaining_cell: bool = False
        self._maintain_findings: bool = access == LedgerAccess.READ_WRITE
        self._maintaining_findings: bool = False
        self._finding_objects: set[str] = set()
        self._finding_searches: set[tuple[str, str]] = set()
        # Whether each blob holds a `path` string that the module scan cannot read; a blob's text never changes.
        self.unread_path_blobs: dict[str, bool] = {}
        # The local root candidates of each commit set; a commit's tree never changes.
        self._footprint_roots: dict[tuple[str, ...], tuple[str, ...]] = {}
        self._object_groups: dict[str, tuple[str, ...]] = {}
        self._search_index: refill_findings.SearchIndex = refill_findings.SearchIndex()
        self._finding_metadata: set[tuple[str, str]] = set()
        self._refill_write_batches: list[RefillWriteBatch] = []
        self._finding_result_stores: list[FindingResults] = []
        self._site_source_versions: tuple[tuple[str, int], ...] = ()
        self._loaded_site_findings: set[str] = set()
        self._loaded_site_holders: set[tuple[str, str]] = set()
        self._judgment_objects: dict[str, bool] = {}
        self._judgment_reads: set[str] = set()
        self._judgment_read_failures: int = 0
        self._finding_reads: list[HeldFindingReads] = []
        self._refill_changes: int = 0
        self._git_common_directories: dict[Path, Path] = {}
        if isinstance(common_directory, Path):
            self._git_common_directories[repo.resolve()] = common_directory
        self._listed_site_observation: ListedSiteObservation | UnobservedListedSites = UnobservedListedSites()
        self._refill_available_blobs: set[str] = set()
        self._git_operation_depth: int = 0
        self._publishing_selection: bool = False
        self._lock_before_reads: bool = False
        self._base_read: tuple[object, ...] = ()
        self._base_indices: tuple[int, ...] = ()
        self.database: Path = database
        self.git_cache: GitReadCache | NoGitReadCache = git_cache
        self._rule_checkouts: list[Path] = []
        self._selection_catalog: tuple[Rule, ...] = ()
        self._selected_rules: dict[tuple[str, bool], Rule] = {}
        self._loaded_catalog: tuple[Rule, ...] | UnloadedRuleCatalog = UnloadedRuleCatalog()
        self._tips: OrderedDict[str, RepositoryTip] = OrderedDict()
        self._fingerprints: dict[tuple[str, CellInputScope, str], str] = {}
        self._inputs: dict[tuple[str, CellInputScope, str], dict[str, TreeEntry]] = {}
        self._rust_codes: dict[str, RustCode | NotTokenized] = {}
        self._reader_blob_facts: dict[str, style_reader.BlobFacts | style_reader.UnreadableFact] = {}
        self._follow_source_facts: style_reader.SourceFactCache | None = None
        self._follow_names_by_blob: dict[str, frozenset[str]] = {}
        self._follow_bodies: OrderedDict[tuple[str, int], tuple[declarations.ReadableBody | declarations.UnreadableBody, int]] = OrderedDict()
        self._follow_body_bytes: int = 0
        self._quiet_follow_read: QuietFollowRead | None = None
        self._quiet_follow_inputs: dict[tuple[str, tuple[str, ...], tuple[CellInputScope, str] | None], str] = {}
        self.reader_module_declarations: dict[str, approved_renames.ModuleDeclarations | approved_renames.UnreadableDeclarationText] = {}
        self.crate_root_folders: dict[PurePosixPath, bool] = {}
        self._reader_prepared_commits: set[str] = set()
        self._tip_facts: TipFacts = TipFacts.PREPARE
        self._limit_tip_cache: bool = False
        self._withdrawing_superseded: bool = False
        self._reader_name_sites: dict[str, tuple[declarations.NameSites | declarations.UnreadableBody, ...]] = {}
        self._ancestors: dict[tuple[str, str], bool] = {}
        self._synced_cell_ancestors: dict[str, bool] = {}
        self._cell_scope_identities: dict[tuple[str, CellInputScope, str, bool], str] = {}
        self._branch_tips: dict[str, str] = {}
        # The declaration step's git reads, by commit: what each stored judged commit resolves to, the paths changed
        # from a read commit to a tip, the files at a tip that hold a name as a word (refill reads them too), and a
        # file's content and items at a commit. Rows are read fresh, so a recheck under the write lock sees another writer's changes.
        self._resolved_commits: dict[str, JudgedCommit | NoJudgedCommit] = {}
        self._changed_paths: dict[tuple[str, str], frozenset[str]] = {}
        self._named_files: dict[tuple[str, str, tuple[str, ...]], tuple[str, ...]] = {}
        self._reader_word_blobs: dict[tuple[style_reader.NameWordClass, str], set[str]] = {}
        self._reader_indexed_blobs: set[tuple[style_reader.NameWordClass, str]] = set()
        self._reader_missing_blobs: set[str] = set()
        self._search_domains: dict[tuple[str, tuple[str, ...]], SearchDomain] = {}
        self._commit_files: dict[tuple[str, str], bytes | Folder | MissingFile] = {}
        # The same bytes by blob id, so a file that no commit changed is read once for every commit.
        self._blob_bytes: dict[str, bytes] = {}
        self._binding_proofs: dict[tuple[str, str, str], BindingProof] = {}
        self._parsed_files: dict[tuple[str, str], DeclaredFile] = {}
        self._declared_blobs: dict[str, DeclaredFile] = {}
        self._active_declarations: dict[str, DeclaredFile] = {}
        self._declared_files: dict[tuple[str, str], tuple[DeclaredItem, ...]] = {}
        self._site_sources: dict[str, finding_sites.SourceSites] = {}
        self._used_site_sources: set[str] = set()
        self._finding_histories: dict[str, FindingSourceHistory] = {}
        self._finding_anchors: dict[HeldFinding, FindingAnchor | NeedsJudgment] = {}
        self._site_maps: dict[tuple[str, str, str], dict[int, int]] = {}
        self._site_evidence: dict[tuple[HeldFinding, str], SiteEvidence] = {}
        self._rust_sites: dict[HeldFinding, SiteEvidence] = {}
        self._rust_sites_snapshot: tuple[str, int] | None = None
        self._follow_evidence: dict[tuple[HeldFinding, str], SiteEvidence] = {}
        self._follow_outcomes_only: bool = False
        self._follow_words: sqlite3.Connection | None = None
        self._follow_items: OrderedDict[str, tuple[DeclaredItem, ...] | style_reader.UnreadableFact] = OrderedDict()
        self._built_rename_evidence: dict[str, BuiltRenameEvidence] = {}
        self._built_rename_objects: dict[str, tuple[str, ...]] = {}
        self._site_rows_version: tuple[int, int] = (-1, -1)
        self._site_rows: dict[tuple[str, str], tuple[Judgment, ...]] = {}
        self._inactive_site_holders: set[tuple[str, str]] = set()
        self._site_holding_rows: dict[tuple[str, str], list[tuple[str, Judgment]]] = {}
        self._site_rule_families: dict[str, str] = {}
        self._file_modules: dict[tuple[str, str], dict[str, RootedFileModule]] = {}
        self._test_file_destinations: dict[str, dict[str, TestFileDestination]] = {}
        self._outside_diffs: dict[tuple[str, str, str, str], str] = {}
        self._extern_names: dict[tuple[str, str], frozenset[str] | UnresolvedTypeArguments] = {}
        self._extern_file_names: dict[tuple[str, str], frozenset[str] | UnresolvedTypeArguments] = {}
        self._trait_imports: dict[tuple[str, str], FileTraitImports] = {}
        self._trait_positions: dict[tuple[str, str, int, str], ImplPosition] = {}
        self._module_links: dict[tuple[str, str], PlainModuleLinks | UnprovedModuleLinks] = {}
        self._type_header_conditions: dict[tuple[str, str, DeclaredItem], bool] = {}
        self._crate_names: dict[tuple[str, str, str], bool] = {}
        self._outside_bodies: dict[tuple[str, str, str, DeclaredItem, str, DeclaredItem], tuple[int, int, tuple[OutsideFailure, ...]]] = {}
        self._item_bodies: dict[tuple[str, str, DeclaredItem], declarations.ReadableBody | declarations.UnreadableBody] = {}
        self._name_sites: dict[tuple[str, str, DeclaredItem], declarations.NameSites | declarations.UnreadableBody] = {}
        if access == LedgerAccess.READ_WRITE:
            database.parent.mkdir(parents=True, exist_ok=True)
        self._staff_resolver: session_staff.RowResolver | None = resolver
        self._reported_missing_holders: set[tuple[Path, str]] = set()
        self._connection: sqlite3.Connection = (
            sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=BUSY_TIMEOUT_SECONDS)
            if access != LedgerAccess.READ_WRITE else sqlite3.connect(database, timeout=BUSY_TIMEOUT_SECONDS))
        if access != LedgerAccess.READ_WRITE:
            try:
                if self._ticket_source is style_config.ReaderSource.RUST:
                    try:
                        self._ticket_writer = style_reader.TicketWriter(self._connection)
                        _ = _decision(self._ticket_writer, "rule-schema", access == LedgerAccess.HELD_CORRECTION_PREVIEW)
                    except (OSError, style_reader.ReaderError, ValueError) as error:
                        raise LedgerError(str(error)) from error
                else:
                    versions = cast(list[tuple[int]], self._connection.execute("SELECT version FROM schema_version").fetchall())
                    supported = {max(MIGRATIONS)}
                    if access == LedgerAccess.HELD_CORRECTION_PREVIEW:
                        supported.update(range(32, max(MIGRATIONS)))
                    if len(versions) != 1 or versions[0][0] not in supported:
                        raise LedgerError("read-only admission requires the current ledger schema; migrate separately")
                if access == LedgerAccess.HELD_CORRECTION_PREVIEW:
                    # Apply normal migrations to a memory copy. Keep the source connection read-only.
                    preview = sqlite3.connect(":memory:", timeout=BUSY_TIMEOUT_SECONDS)
                    try:
                        self._connection.backup(preview)
                    except BaseException:
                        preview.close()
                        raise
                    self._connection.close()
                    self._connection = preview
            except BaseException:
                self.close()
                raise
            if access == LedgerAccess.READ_ONLY:
                return
        self.style_counts: style_item.TicketCounts = style_item.TicketCounts(self._connection)
        try:
            _ = self._connection.execute("PRAGMA foreign_keys=ON")
            _ = self._connection.execute("BEGIN IMMEDIATE")
            if self._ticket_source is style_config.ReaderSource.RUST:
                try:
                    self._ticket_writer = style_reader.TicketWriter(self._connection, migrate=True)
                except sqlite3.OperationalError as error:
                    if re.fullmatch(r"unsupported ledger schema version [0-9]+", str(error)):
                        raise CheckCouldNotRun(str(error)) from error
                    raise
                except (OSError, style_reader.ReaderError, ValueError) as error:
                    raise LedgerError(str(error)) from error
            else:
                self._open_schema()
            self._connection.commit()
            if access == LedgerAccess.HELD_CORRECTION_PREVIEW:
                _ = self._connection.execute("PRAGMA query_only=ON")
        except BaseException:
            # A locked or newer ledger fails here; close so the caller holds no connection.
            self.close()
            raise

    def _open_schema(self) -> None:
        _ = self._connection.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
        versions = cast(list[tuple[int]], self._connection.execute("SELECT version FROM schema_version").fetchall())
        version = versions[0][0] if versions else 0
        if version > max(MIGRATIONS):
            raise CheckCouldNotRun(f"unsupported ledger schema version {version}")
        for number, migration in sorted(MIGRATIONS.items()):
            if number > version:
                statement = ""
                for fragment in migration.split(";"):
                    statement += fragment + ";"
                    if sqlite3.complete_statement(statement):
                        existing_tip_reads = statement.strip() == ADD_CELL_TIP_READS and self._connection.execute(
                            "SELECT 1 FROM pragma_table_info('refill_cells') WHERE name='tip_reads'").fetchone() is not None
                        if statement.strip("; \n") and not existing_tip_reads:
                            _ = self._connection.execute(statement)
                        statement = ""
                _ = self._connection.execute("DELETE FROM schema_version")
                _ = self._connection.execute("INSERT INTO schema_version VALUES (?)", (number,))
        # These indexes change query plans only. Schema 52 readers can use the same ledger.
        _ = self._connection.execute(
            "CREATE INDEX IF NOT EXISTS withdrawal_open_findings ON held_findings(rule,rule_blob) "
            + "WHERE state IN ('unfiled','filed')")
        _ = self._connection.execute(
            "CREATE INDEX IF NOT EXISTS withdrawal_open_tickets ON tickets(id) WHERE state IN ('queued','assigned')")
        _ = self._connection.execute(
            "CREATE INDEX IF NOT EXISTS withdrawal_recent_judgments ON judgments(rule,recorded_at) "
            + "WHERE verdict!='removed'")
        _ = self._connection.execute(
            "CREATE INDEX IF NOT EXISTS judgments_ticket_cell ON judgments(ticket,rule,path,recorded_at DESC,id DESC)")
        _ = self._connection.execute(
            "CREATE INDEX IF NOT EXISTS proposal_completion ON held_findings(proposal,state) "
            + "WHERE proposal<>'' AND state<>'withdrawn'")
        _ = self._connection.execute(
            "CREATE INDEX IF NOT EXISTS proposal_findings_order ON held_findings(proposal,created_at,finding_id)")

    @contextmanager
    def selection_write(self) -> Generator[None]:
        """Hold the write lock and commit completed effects even if a later effect fails."""
        with self.style_counts.selection(), self._write_transaction(immediate=True):
            self._publishing_selection = True
            try:
                yield
            except BaseException:
                self._connection.commit()
                raise
            finally:
                self._publishing_selection = False
                self._base_read = ()
                self._base_indices = ()

    @contextmanager
    def selection_effect(self) -> Generator[None]:
        """Roll back the ledger writes of a failed effect during a selection write."""
        if self._publishing_selection:
            with self._write_transaction():
                yield
        else:
            yield

    def _retry[T](self, attempt: Callable[[], T]) -> T:
        """Run attempt again while the ledger changes. The last attempt takes the write lock before it reads.

        The attempts check the revision of the complete ledger, so each write of another session makes one fail.
        Under the lock no other session writes, and the last attempt cannot fail for this reason.
        """
        if self._ticket_writer is None or not self._maintain_findings or self._connection.in_transaction:
            return retry_on_change(attempt)
        return retry_on_change(attempt, self._locked_attempt)

    @contextmanager
    def _locked_attempt(self) -> Generator[None]:
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            self._lock_before_reads = True
            try:
                yield
            finally:
                self._lock_before_reads = False

    def _in_own_transaction(self) -> bool:
        """Whether an open transaction can hold rows that a separate process cannot read."""
        return self._connection.in_transaction and not self._lock_before_reads

    @contextmanager
    def _write_transaction(self, *, immediate: bool = False) -> Generator[None]:
        if self._lock_before_reads:
            self._lock_before_reads = False
            yield
            return
        if not self._publishing_selection:
            with self._connection:
                if immediate:
                    _ = self._connection.execute("BEGIN IMMEDIATE")
                yield
            return
        # An effect can retry its own write without releasing the outer write lock.
        _ = self._connection.execute("SAVEPOINT selection_effect")
        try:
            yield
        except BaseException:
            self._base_read = ()
            _ = self._connection.execute("ROLLBACK TO selection_effect")
            raise
        finally:
            _ = self._connection.execute("RELEASE selection_effect")

    def selection_revision(self) -> int | None:
        """Read the revision on the connection that publishes the selection."""
        if self._ticket_writer is not None:
            return cast(int | None, _decision(self._ticket_writer, "revision", True))
        if self._connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ledger_revision'"
        ).fetchone() is None:
            return None
        row = cast(tuple[int] | None, self._connection.execute(
            "SELECT revision FROM ledger_revision WHERE id=1").fetchone())
        if row is None:
            raise LedgerError("ledger_revision: missing row 1")
        return row[0]

    @contextmanager
    def git_operation(self, context: str) -> Generator[None]:
        """Translate once, after transaction rollback; retain nested operation names."""
        self._git_operation_depth += 1
        try:
            yield
        except GitReadFailed as error:
            if self._git_operation_depth > 1:
                error.operations = (context, *error.operations)
                raise
            nested = " (" + ", ".join(part.rsplit(" ", 1)[-1] for part in error.operations) + ")" if error.operations else ""
            raise LedgerError(f"{context}{nested}: {error}") from error
        finally:
            self._git_operation_depth -= 1

    @property
    def _catalog(self) -> tuple[Rule, ...]:
        if isinstance(self._loaded_catalog, UnloadedRuleCatalog):
            self._loaded_catalog = self._load_rules()
        return self._loaded_catalog

    @_catalog.setter
    def _catalog(self, catalog: tuple[Rule, ...]) -> None:
        self._loaded_catalog = catalog

    def _load_rules(self) -> tuple[Rule, ...]:
        if self._ticket_writer is not None:
            selected = _decision(self._ticket_writer, "rule-checkout", str(self.repo), list(map(str, self._rule_checkouts)))
            return rule_catalog.load_rules(Path(str(selected)))
        checkout = self._rule_checkouts[-1] if self._rule_checkouts else self.repo
        return rule_catalog.load_rules(checkout)

    @contextmanager
    def rules_from_checkout(self, checkout: Path) -> Generator[None]:
        """Scope rule reads to an execution checkout; Git, SQL and claims stay canonical.

        Restore the prior derived catalog even on interruption, without rereading a mutable
        checkout. Nested scopes retain the caller's rule source and catalog.
        """
        previous = self._loaded_catalog
        self._rule_checkouts.append(checkout)
        self._loaded_catalog = UnloadedRuleCatalog()
        try:
            yield
        finally:
            _ = self._rule_checkouts.pop()
            self._loaded_catalog = previous

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> Ledger:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None) -> None:
        self.close()

    def synced_commit(self) -> str:
        """The synced tip as it is stored, with no catalog or coverage work."""
        rows = cast(list[tuple[str]], self._connection.execute("SELECT tip FROM sync WHERE id=1").fetchall())
        if not rows:
            raise LedgerError("no synced tip; run set-tip first")
        return rows[0][0]

    def revision(self) -> int:
        """Read the current revision of the ledger."""
        if self._ticket_writer is not None:
            return cast(int, _decision(self._ticket_writer, "revision", False))
        row = cast(tuple[int] | None, self._connection.execute(
            "SELECT revision FROM ledger_revision WHERE id=1").fetchone())
        if row is None:
            raise LedgerError("the ledger has no revision")
        return row[0]

    @property
    def reader_source(self) -> style_config.ReaderSource:
        """The reader source resolved when this ledger opened."""
        return self._reader_source

    def tree_entries(self, revision: str) -> dict[str, TreeEntry]:
        """Read an inventory without reading the reader configuration again."""
        return tree_entries(self.repo, revision, reader_source=self._reader_source)

    def _synced_tip(self) -> RepositoryTip:
        return self._tip(self.synced_commit())

    @contextmanager
    def on_demand_tip_facts(self, *, limit_trees: bool = False) -> Generator[None]:
        """Read facts only when a source proof needs them."""
        previous = self._tip_facts
        previous_limit = self._limit_tip_cache
        self._tip_facts = TipFacts.ON_DEMAND
        self._limit_tip_cache = previous_limit or limit_trees
        try:
            yield
        finally:
            self._tip_facts = previous
            self._limit_tip_cache = previous_limit

    def _tip(self, commit: str, *, facts: TipFacts = TipFacts.PREPARE) -> RepositoryTip:
        # Only full object names are immutable; resolve branch names before either cache.
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            commit = _git(self.repo, "rev-parse", "--verify", f"{commit}^{{commit}}")
        if isinstance(self.git_cache, GitReadCache):
            tip = self.git_cache.tip(commit)
        else:
            if commit not in self._tips:
                self._tips[commit] = (_tip(self.repo, commit, reader_source=self._reader_source) if self._reader_source == style_config.ReaderSource.RUST
                                      else _read_tip(self.repo, commit))
            tip = self._tips[commit]
            if self._limit_tip_cache:
                self._tips.move_to_end(commit)
                while len(self._tips) > FOLLOW_BUILT_TREES:
                    _ = self._tips.popitem(last=False)
        if (facts == self._tip_facts == TipFacts.PREPARE and self.reader_source == style_config.ReaderSource.RUST
                and not self._withdrawing_superseded
                and tip.commit not in self._reader_prepared_commits):
            self.prepare_blob_facts(tuple(blob for path, blob in tip.blobs.items() if path.endswith(".rs")))
            self._reader_prepared_commits.add(tip.commit)
        if self._maintaining_cell:
            self._judgment_reads.update(tip.read_objects)
        if self._maintaining_findings:
            self._finding_objects.add(self._tip_group(tip))
        return tip

    def prepare_blob_facts(self, blobs: Sequence[str]) -> None:
        """Read all missing Rust facts in one request for this ledger."""
        if self.reader_source != style_config.ReaderSource.RUST:
            return
        unread = tuple(dict.fromkeys(blob for blob in blobs if blob not in self._reader_blob_facts))
        cached = self._follow_source_facts
        if cached is not None:
            for blob in unread:
                reading = cached.blob(blob)
                if reading is not None:
                    self._reader_blob_facts[blob] = reading
            unread = tuple(blob for blob in unread if blob not in self._reader_blob_facts)
        if unread:
            with _reader_prerequisite():
                readings = style_reader.read_blob_facts(self.repo, unread)
                if cached is not None:
                    for blob, reading in readings.items():
                        if isinstance(reading, style_reader.BlobFacts):
                            cached.store_blob(blob, reading)
                self._reader_blob_facts.update(
                    (blob, reading) for blob, reading in readings.items()
                    if not isinstance(reading, style_reader.UnreadableFact)
                    or reading.reason != style_reader.UnreadableReason.MISSING_BLOB)

    def blob_facts(self, blob: str) -> style_reader.BlobFacts:
        """Return a prepared blob reading or report an unavailable prerequisite."""
        self.prepare_blob_facts((blob,))
        reading = self._reader_blob_facts.get(blob, style_reader.UnreadableFact(style_reader.UnreadableReason.MISSING_BLOB))
        if isinstance(reading, style_reader.UnreadableFact):
            raise CheckCouldNotRun(f"reader blob {blob}: {reading.reason.value}")
        return reading

    def _tip_group(self, tip: RepositoryTip) -> str:
        """Name the commit, trees and inputs that a tip read, stored once."""
        return self._object_group(refill_findings.OBJECT_GROUP_PREFIX + "tip:" + tip.commit, tip.read_objects)

    def _object_group(self, name: str, members: tuple[str, ...]) -> str:
        """Keep an immutable object group in memory and publish it once for each write batch."""
        _ = self._object_groups.setdefault(name, members)
        self._finding_results().publish_group(name, members)
        return name

    def _search_locale(self) -> tuple[str, ...]:
        """The locale that sets word boundaries for indexed searches."""
        return tuple(os.environ.get(key, "") for key in ("LC_ALL", "LC_CTYPE", "LANG"))

    def _fingerprint(self, tip: RepositoryTip, scope: CellInputScope, path: str) -> str:
        key = _input_key(tip, scope, path)
        if key not in self._fingerprints:
            self._fingerprints[key] = _fingerprint(self.repo, tip, scope, path)
        return self._fingerprints[key]

    def _scope_inputs(self, tip: RepositoryTip, scope: CellInputScope, path: str) -> dict[str, TreeEntry]:
        """What _inputs selects, selected once."""
        key = _input_key(tip, scope, path)
        if key not in self._inputs:
            self._inputs[key] = _inputs(tip, scope, path)
        return self._inputs[key]

    def git_common_directory(self, directory: Path) -> Path:
        """Resolve each Git directory once per ledger command."""
        directory = directory.resolve()
        if directory not in self._git_common_directories:
            self._git_common_directories[directory] = Path(_git(directory, "rev-parse", "--path-format=absolute",
                                                                "--git-common-dir"))
        return self._git_common_directories[directory]

    def _judgment_facts(self) -> RefillFacts:
        common = self.git_common_directory(self.repo)
        objects = common / "objects"
        status = objects.stat()
        store = input_identity((str(common), status.st_dev, status.st_ino))
        writes = self._refill_write_batches[-1] if self._refill_write_batches else ImmediateRefillWrites()
        return RefillFacts(self._connection, store, "", rust=self._ticket_writer is not None,
                           on_derived_write=self._note_refill_changes, writes=writes)

    def _note_refill_changes(self, changes: int) -> None:
        self._refill_changes += changes

    def _finding_results(self) -> FindingResults:
        if self._finding_result_stores:
            return self._finding_result_stores[-1]
        facts = self._judgment_facts()
        facts.catalog = input_identity((str(self.repo), tuple(map(str, self._rule_checkouts)), facts.object_store))
        return FindingResults(facts, self._search_index)

    @contextmanager
    def _refill_publication(self) -> Generator[None]:
        """Commit derived writes together after all source proofs finish."""
        if self._refill_write_batches or not self._maintain_findings or self._connection.in_transaction or self._git_operation_depth:
            yield
            return
        batch = RefillWriteBatch()
        self._refill_write_batches.append(batch)
        results = self._finding_results()
        self._finding_result_stores.append(results)
        try:
            yield
            self._flush_refill_writes()
        finally:
            _ = self._finding_result_stores.pop()
            _ = self._refill_write_batches.pop()

    def _flush_refill_writes(self) -> None:
        """Commit the open batch's queued writes, so finished reads do not hold them in memory."""
        if not self._refill_write_batches or self._connection.in_transaction or self._git_operation_depth:
            return
        results = self._finding_result_stores[-1]
        self._refill_write_batches[-1].flush(results.facts)
        results.search.stored_groups.update(results.published_groups)

    def _decode_finding_proof(self, source: str) -> object:
        types = refill_findings.proof_types(globals(), vars(declarations), vars(finding_sites), vars(approved_renames), vars(refill_findings))
        return decode_proof(source, types)

    def footprint_roots(self, commits: tuple[str, ...]) -> tuple[str, ...]:
        """Return local root candidates used by the existing footprint readers, once for each commit set."""
        if commits not in self._footprint_roots:
            if self._ticket_writer is not None:
                paths = [path for commit in commits for path in self._tip(commit).blobs]
                self._footprint_roots[commits] = tuple(cast(list[str], _decision(self._ticket_writer, "search-roots", paths)))
            else:
                self._footprint_roots[commits] = tuple(sorted({str(parent) for commit in commits for path in self._tip(commit).blobs
                                                               if path.endswith(".rs") for parent in PurePosixPath(path).parents}))
        return self._footprint_roots[commits]

    def record_finding_sources(self, commits: tuple[str, ...], blobs: tuple[str, ...]) -> None:
        """Record the immutable inputs read by the current finding calculation."""
        if self._maintaining_findings:
            for commit in commits:
                self._finding_objects.add(self._tip_group(self._tip(commit)))
            self._finding_objects.update(blobs)

    def finding_source_fact[T](self, kind: str, blob: str, calculate: Callable[[], T], decode: Callable[[str], T]) -> T:
        """Share compact blob facts only during a maintained source observation."""
        if not self._maintaining_findings:
            return calculate()
        self._finding_objects.add(blob)
        if not self._judgment_objects_available((blob,)):
            _ = _git_bytes(self.repo, "cat-file", "blob", blob)
        return self._finding_results().source_fact(kind, blob, calculate, decode)

    def _finding_edges(self, finding: HeldFinding, *, built: bool = False) -> tuple[tuple[str, str, str], ...]:
        if self._ticket_writer is not None:
            return self._search_edges([{
                "finding": finding.finding_id, "ticket": finding.ticket, "rule_blob": finding.rule_blob,
                "build_tickets": [finding.build_ticket.ticket] if isinstance(finding.build_ticket, BuildTicket) else [],
                "built": built, "rule": finding.rule}])
        edges = [("held_findings", finding.finding_id, ""), ("tickets", finding.ticket, ""),
                 ("rule_texts", finding.rule_blob, "")]
        if isinstance(finding.build_ticket, BuildTicket):
            edges.append(("tickets", finding.build_ticket.ticket, ""))
        if not built:
            edges.extend((("judgment_rule", finding.rule, ""), ("judgment_rule", base_rule(finding.rule), ""),
                          ("built_membership", "built", "")))
        edges.extend(self._search_edges())
        return tuple(dict.fromkeys(edges))

    def _search_edges(self, sources: Sequence[dict[str, object]] = ()) -> tuple[tuple[str, str, str], ...]:
        """One reference to each search domain that the current finding read."""
        if self._ticket_writer is not None:
            request = self._finding_results().facts.rust
            assert request is not None
            rows = cast(list[tuple[str, str, str]], request("lookup-footprint-edges", sources, tuple(self._finding_searches)))
            return tuple((kind, key, version) for kind, key, version in rows)
        return tuple(("search_domain", group, commit) for group, commit in sorted(self._finding_searches))

    @contextmanager
    def _finding_observation(self, *, refresh_objects: bool = True) -> Generator[None]:
        """Maintain read results without changing ticket mutation proofs."""
        previous = self._maintaining_findings
        if self._ticket_writer is not None:
            self._maintaining_findings = bool(_decision(self._ticket_writer, "search-maintain", self._maintain_findings,
                                                        self._connection.in_transaction, self._git_operation_depth))
        else:
            self._maintaining_findings = (self._maintain_findings and not self._connection.in_transaction
                                           and not self._git_operation_depth)
        if not previous:
            # A selection checks each Git object once; the objects of a refill do not leave the object store.
            if refresh_objects and not self._finding_reads:
                self._judgment_objects.clear()
            self._finding_objects = set()
            self._finding_searches = set()
        try:
            with self._refill_publication():
                yield
        finally:
            self._maintaining_findings = previous

    def prepare_finding_footprints(self) -> None:
        """Start one footprint observation with one object availability batch; a selection runs the batch once."""
        if self._finding_reads and self._finding_reads[0].footprints_prepared:
            return
        with self._finding_observation():
            if self._maintaining_findings:
                self._finding_results().prepare_footprints(self._judgment_objects_available)
                if self._finding_reads:
                    self._finding_reads[0].footprints_prepared = True

    def stored_finding_footprint(self, finding: HeldFinding, view: str, inputs: object) -> FindingFootprint | UnstoredFact:
        """The saved footprint that `finding_footprint` returns without a calculation."""
        with self._finding_observation(refresh_objects=False):
            if not self._maintaining_findings:
                return UnstoredFact()
            stored = self._finding_results().load(finding.finding_id, "footprint:" + view,
                                                  self._footprint_identity(finding, inputs),
                                                  self._judgment_objects_available, lambda _: False)
            return (cast(FindingFootprint, self._decode_finding_proof(stored.result))
                    if isinstance(stored, StoredFindingProof) else UnstoredFact())

    def _footprint_identity(self, finding: HeldFinding, inputs: object) -> object:
        if self._ticket_writer is not None:
            return _decision(self._ticket_writer, "search-identity", (finding.finding_id, finding.path, finding.kind,
                             finding.before, finding.after, encode_proof(inputs)), self._search_locale())
        return (finding.path, finding.kind, finding.before, finding.after,
                self.finding_needs(finding.finding_id), encode_proof(inputs), self._search_locale())

    def finding_footprint(self, finding: HeldFinding, view: str, inputs: object,
                          calculate: Callable[[], FindingFootprint]) -> FindingFootprint:
        """Maintain source paths independently of live availability."""
        with self._finding_observation(refresh_objects=False):
            if not self._maintaining_findings:
                return calculate()
            results = self._finding_results()
            identity = self._footprint_identity(finding, inputs)
            stored = results.load(finding.finding_id, "footprint:" + view, identity,
                                  self._judgment_objects_available, lambda _: False)
            if isinstance(stored, StoredFindingProof):
                return cast(FindingFootprint, self._decode_finding_proof(stored.result))
            versions = results.facts.source_versions()
            with self._finding_sources():
                result = calculate()
                objects = tuple(sorted(self._finding_objects))
                searches = self._search_edges()
            present = self._judgment_objects_available(objects)
            if results.facts.rust:
                dependencies = cast(list[str] | None, results.facts.rust(
                    "lookup-footprint-dependencies", [(name, self._judgment_objects[name]) for name in objects]))
                if dependencies is None:
                    return result
                objects = tuple(dependencies)
                edges = searches
            elif present:
                edges = (("finding_needs_membership", finding.finding_id, ""), *searches)
            else:
                return result
            results.store(finding.finding_id, "footprint:" + view, identity, result, versions,
                          edges, objects, (), footprint=result.files)
            self._flush_refill_writes()
            return result

    def _judgment_objects_available(self, objects: tuple[str, ...]) -> bool:
        prefix = refill_findings.OBJECT_GROUP_PREFIX
        for group in dict.fromkeys(name for name in objects if name.startswith(prefix) and name not in self._judgment_objects):
            members = self._object_group_members(group)
            self._judgment_objects[group] = (not isinstance(members, UnstoredFact)
                                             and self._judgment_objects_available(members))
        unread = tuple(dict.fromkeys(name for name in objects if name not in self._judgment_objects))
        groups: dict[Path, list[tuple[str, str]]] = {}
        for name in unread:
            if name.startswith("rule:"):
                repository, object_id = cast(tuple[str, str], json.loads(name.removeprefix("rule:")))
                groups.setdefault(Path(repository), []).append((name, object_id))
            else:
                groups.setdefault(self.repo, []).append((name, name))
        for repository, names in groups.items():
            result = _git_bytes(repository, "cat-file", "--batch-check=%(objectname) %(objecttype)",
                                input="".join(object_id + "\n" for _, object_id in names).encode())
            replies = result.stdout.decode(errors="replace").splitlines()
            for (name, object_id), reply in zip(names, replies, strict=True):
                self._judgment_objects[name] = reply.startswith(object_id + " ") and not reply.endswith(" missing")
        return all(self._judgment_objects[name] for name in objects)

    def _object_group_members(self, name: str) -> tuple[str, ...] | UnstoredFact:
        """Read an object group from this run, or from the ledger."""
        members = self._object_groups.get(name)
        if members is not None:
            return members
        stored = self._finding_results().group_members(name)
        if not isinstance(stored, UnstoredFact):
            stored = tuple(sys.intern(member) for member in stored)
            self._object_groups[name] = stored
        return stored

    def _judgment_rule_matches(self, blob: str, rule: Rule) -> bool:
        repository = next((parent for parent in rule.path.parents if (parent / ".git").exists()), None)
        if repository is not None and blob != rule.blob:
            self._judgment_reads.add("rule:" + json.dumps((str(repository), blob), separators=(",", ":")))
        if self._ticket_writer is not None:
            return self._pin_matches(self._ticket_writer, rule, blob, "")
        return rule_catalog.judged_text_unchanged(blob, rule)

    @staticmethod
    def _pin_matches(writer: style_reader.TicketWriter, rule: Rule, blob: str, compared: str) -> bool:
        identities = rule_catalog.historical_identities({blob, compared or rule.blob}, rule)
        return bool(_decision(writer, "rule-pin", blob, compared, rule.blob, identities))

    def _finding_rule_matches(self, blob: str, rule: Rule, *, compared_blob: str = "") -> bool:
        if self._maintaining_findings:
            repository = next((parent for parent in rule.path.parents if (parent / ".git").exists()), None)
            if repository is not None and blob != rule.blob:
                self._finding_objects.add("rule:" + json.dumps((str(repository), blob), separators=(",", ":")))
        if self._ticket_writer is not None:
            return self._pin_matches(self._ticket_writer, rule, blob, compared_blob)
        return rule_catalog.judged_text_unchanged(blob, rule, compared_blob=compared_blob)

    def _rust_code(self, blob: str) -> RustCode | NotTokenized:
        """What _rust_code reads in a blob, read once."""
        self._judgment_reads.add(blob)
        if self._maintaining_findings:
            self._finding_objects.add(blob)
        if self.reader_source == style_config.ReaderSource.RUST:
            if ((self._withdrawing_superseded or self._tip_facts == TipFacts.ON_DEMAND)
                    and blob not in self._reader_blob_facts):
                if blob not in self._rust_codes:
                    self._rust_codes[blob] = _read_rust_code(self.repo, blob)
                return self._rust_codes[blob]
            code = self.blob_facts(blob).code
            return RustCode(code.digest) if isinstance(code, style_reader.CodeIdentity) else NOT_TOKENIZED
        if self._ticket_writer is not None:
            if blob not in self._rust_codes:
                self._rust_codes[blob] = _read_rust_code(self.repo, blob)
            return self._rust_codes[blob]
        facts = self._judgment_facts() if self._maintaining_cell else None
        if facts is not None and self._judgment_objects_available((blob,)):
            stored = facts.input_fact("rust_code", blob, JUDGMENT_READER_VERSION)
            if not isinstance(stored, UnstoredFact):
                return RustCode(bytes.fromhex(stored)) if stored else NOT_TOKENIZED
        if blob not in self._rust_codes:
            if isinstance(self.git_cache, GitReadCache):
                self.git_cache.read_blobs((blob,))
                self._rust_codes[blob] = _rust_code(self.git_cache.contents[blob])
            else:
                result = _git_bytes(self.repo, "cat-file", "blob", blob)
                self._rust_codes[blob] = _rust_code(result.stdout)
        if facts is not None:
            code = self._rust_codes[blob]
            facts.publish_input("rust_code", blob, JUDGMENT_READER_VERSION,
                                code.digest.hex() if isinstance(code, RustCode) else "")
        return self._rust_codes[blob]

    def _judged_commit_missing(self, commit: str) -> bool:
        """A missing historical judgment cannot judge current inputs; a failed lookup still refuses."""
        result = _git_bytes(self.repo, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}", answers=GitExitAnswers(frozenset({0, 1})))
        if self._ticket_writer is not None:
            return bool(_decision(self._ticket_writer, "rule-missing", result.returncode))
        return result.returncode == 1

    @staticmethod
    def _scope_plan(writer: style_reader.TicketWriter, row: Judgment, scope: CellInputScope) -> tuple[CellInputScope, str]:
        effective, read = cast(tuple[str, str], _decision(writer, "rule-scope", row.declared_scope, scope,
                                                         row.input_scope, isinstance(row.reads, ReadFiles)))
        return CellInputScope(effective), read

    def _judgment_inputs_match(self, row: Judgment, tip: RepositoryTip, scope: CellInputScope, path: str,
                               family: Family | None, *, synced: bool = False) -> bool:
        """Reuse only comparisons with the same immutable inputs and policy."""
        if not self._maintaining_cell:
            return self._compare_judgment_inputs(row, tip, scope, path, family)
        if self._ticket_writer is not None:
            effective, read = self._scope_plan(self._ticket_writer, row, scope)
            member = path if read == "files" else _input_key(tip, effective, path)[2]
        else:
            effective = _comparison_scope(row.declared_scope, scope)
            member = (path if isinstance(row.reads, ReadFiles) else _input_key(tip, effective, path)[2])
        key = (row.commit, row.input_fingerprint, row.input_scope, row.declared_scope,
               asdict(row.reads), tip.commit, effective, member, family)
        facts = self._judgment_facts()
        stored = facts.input_fact("scope_comparison", key, JUDGMENT_READER_VERSION)
        if not isinstance(stored, UnstoredFact):
            matched, required = cast(tuple[bool, list[str]], json.loads(stored))
            self._judgment_reads.update(name for name in required if not synced or name != tip.commit or name == row.commit)
            if self._judgment_objects_available(tuple(required)):
                return matched
        previous = self._judgment_reads
        self._judgment_reads = {row.commit, tip.commit}
        failures = self._judgment_read_failures
        try:
            matched = self._compare_judgment_inputs(row, tip, scope, path, family)
            required = sorted(self._judgment_reads)
            if failures == self._judgment_read_failures and self._judgment_objects_available(tuple(required)):
                facts.publish_input("scope_comparison", key, JUDGMENT_READER_VERSION, json.dumps((matched, required)))
            return matched
        finally:
            if synced and tip.commit != row.commit:
                self._judgment_reads.discard(tip.commit)
            previous.update(self._judgment_reads)
            self._judgment_reads = previous

    def _compare_inputs_in_rust(self, writer: style_reader.TicketWriter, row: Judgment, tip: RepositoryTip,
                                scope: CellInputScope, path: str, family: Family | None) -> bool:
        effective, read = self._scope_plan(writer, row, scope)
        previous = row.input_fingerprint
        if read == "historical":
            previous = self._fingerprint(self._tip(row.commit), effective, path)
        files = cast(ReadFiles, row.reads)
        current = (_read_fingerprint(tip, path, files) if read == "files"
                   else self._fingerprint(tip, effective, path))
        result = _decision(writer, "rule-inputs", previous, current, family)
        if isinstance(result, bool):
            return result

        def entries(source: RepositoryTip) -> dict[str, tuple[str, str, str]]:
            inputs = (_read_inputs(source, path, files) if read == "files"
                      else self._scope_inputs(source, effective, path))
            return {name: (item.mode, item.kind, item.object) for name, item in inputs.items()}

        def digest(blob: str) -> str:
            code = self._rust_code(blob)
            return code.digest.hex() if isinstance(code, RustCode) else ""

        pairs = cast(list[tuple[str, str]], _decision(writer, "rule-changes",
                     list(entries(self._tip(row.commit)).items()), entries(tip)))
        matched = False
        for old, new in pairs:
            before = digest(old) if old else ""
            action = _decision(writer, "rule-code", before, None)
            if action == "read":
                action = _decision(writer, "rule-code", before, digest(new))
            matched = bool(action)
            if not matched:
                break
        return matched

    def _compare_judgment_inputs(self, row: Judgment, tip: RepositoryTip, scope: CellInputScope, path: str, family: Family | None) -> bool:
        """Whether the judged inputs are unchanged at tip.

        Names rules judge comment text, so their inputs must be byte equal. A modules judgment also matches when only
        comments other than inner docs changed; that check reads the inputs at the judged commit, so it runs only
        after the fingerprints differ.
        """
        try:
            if self._ticket_writer is not None:
                return self._compare_inputs_in_rust(self._ticket_writer, row, tip, scope, path, family)
            if isinstance(row.reads, ReadFiles):
                if row.input_fingerprint == _read_fingerprint(tip, path, row.reads):
                    return True
                if family != "modules":
                    return False
                return _only_comments_changed(_read_inputs(self._tip(row.commit), path, row.reads),
                                              _read_inputs(tip, path, row.reads), self._rust_code)
            scope = _comparison_scope(row.declared_scope, scope)
            previous = (row.input_fingerprint if row.input_scope == scope
                        else self._fingerprint(self._tip(row.commit), scope, path))
            if previous == self._fingerprint(tip, scope, path):
                return True
            if family != "modules":
                return False
            return _only_comments_changed(self._scope_inputs(self._tip(row.commit), scope, path),
                                          self._scope_inputs(tip, scope, path), self._rust_code)
        except GitReadFailed:
            self._judgment_read_failures += 1
            if self._judged_commit_missing(row.commit):
                return False
            raise
        except LedgerError:
            self._judgment_read_failures += 1
            return False

    def _is_ancestor(self, commit: str, tip: str) -> bool:
        self._judgment_reads.update((commit, tip))
        if self._maintaining_findings:
            self._finding_objects.update((commit, tip))
        key = (commit, tip)
        facts = self._judgment_facts() if self._maintaining_cell else None
        if facts is not None:
            stored = facts.input_fact("ancestor", key, JUDGMENT_READER_VERSION)
            if not isinstance(stored, UnstoredFact) and self._judgment_objects_available(key):
                return stored == "true"
        ancestor = self._read_ancestry(commit, tip)
        if facts is not None and self._judgment_objects_available(key):
            facts.publish_input("ancestor", key, JUDGMENT_READER_VERSION, "true" if ancestor else "false")
        return ancestor

    def _read_ancestry(self, commit: str, tip: str) -> bool:
        key = (commit, tip)
        if key not in self._ancestors:
            result = _git_bytes(self.repo, "merge-base", "--is-ancestor", commit, tip, answers=GitExitAnswers(frozenset({0, 1})))
            self._ancestors[key] = result.returncode == 0
        quiet = self._quiet_follow_read
        if quiet is not None and quiet.tip.commit == tip:
            if re.fullmatch(r"[0-9a-f]{40}", commit):
                quiet.ancestry[commit] = self._ancestors[key]
            else:
                quiet.reusable = False
        return self._ancestors[key]

    def _synced_cell_ancestor(self, facts: RefillFacts, commit: str, tip: str) -> bool:
        """Reuse a true answer while its witness is still in the synced history."""
        if commit in self._synced_cell_ancestors:
            return self._synced_cell_ancestors[commit]
        key = (facts.object_store, commit)
        stored = cast(tuple[str] | None, self._connection.execute(
            "SELECT witness FROM refill_cell_ancestors WHERE object_store=? AND judgment_commit=?", key).fetchone())
        if stored is not None and self._judgment_objects_available((commit, stored[0])):
            try:
                if self._read_ancestry(stored[0], tip):
                    self._synced_cell_ancestors[commit] = True
                    return True
            except GitReadFailed:
                pass
        answer = self._read_ancestry(commit, tip)
        self._synced_cell_ancestors[commit] = answer

        def publish() -> None:
            if answer:
                _ = self._connection.execute(
                    "INSERT INTO refill_cell_ancestors VALUES (?,?,?) "
                    + "ON CONFLICT(object_store,judgment_commit) DO UPDATE SET witness=excluded.witness", (*key, tip))
            elif stored is not None:
                _ = self._connection.execute(
                    "DELETE FROM refill_cell_ancestors WHERE object_store=? AND judgment_commit=? AND witness=?",
                    (*key, stored[0]))

        if answer or stored is not None:
            facts.publish(publish)
        return answer

    def _write_row(self, action: str, sql: str, values: tuple[str, ...]) -> None:
        """Keep SQLite errors visible to the caller. Only Python uses the SQL argument."""
        if self._ticket_source is style_config.ReaderSource.PYTHON:
            _ = self._connection.execute(sql, values)
            return
        if not self._connection.in_transaction:
            _ = self._connection.execute("BEGIN IMMEDIATE")
        if self._ticket_writer is None:
            raise LedgerError("the ticket writer requires a writable ledger")
        if self._ticket_writer.write(action, values) != {"status": "applied"}:
            raise LedgerError(f"cargo style ticket {action} did not apply the checked change")

    def set_tip(self, tip: str, style_branch: str | None = None) -> None:
        self._sync_tip(tip, style_branch, ensure=False)

    def _sync_tip(self, tip: str, style_branch: str | None, *, ensure: bool) -> None:
        version = expected = 0
        updates: object = None
        if self._ticket_writer is not None:
            result = self._ticket_decision("sync", str(self.repo), tip, style_branch, ensure)
            if result is None:
                return
            commit, style_branch, expected, version, updates = cast(tuple[str, str | None, int, int, object], result)
        else:
            commit = _git(self.repo, "rev-parse", "--verify", f"{tip}^{{commit}}")
            if style_branch is not None:
                style_branch = "refs/heads/" + style_branch.removeprefix("refs/heads/")
                _check_ref_format(self.repo, style_branch)
        # The sites exist before the tip is visible, so the write lock holds only the sync row.
        changes = self._connection.total_changes
        self._catalog = self._load_rules()
        self._refresh_sites(self._tip(commit))
        if updates is not None and changes != self._connection.total_changes:
            # Site refresh can advance our own revision. Only other connections change data_version.
            expected = self.revision()
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            if updates is not None:
                if self.revision() != expected or self._connection.execute("PRAGMA data_version").fetchone()[0] != version:
                    # Another session wrote after the plan. Plan again under the lock, as the Python writer always does.
                    result = self._ticket_decision("sync", str(self.repo), commit, style_branch, False)
                    updates = cast(tuple[str, str | None, int, int, object], result)[4]
                if isinstance(updates, dict):
                    holder, paths = cast(tuple[str, list[str]], cast(dict[str, object], updates)["overlap"])
                    raise TicketPathOverlap(frozenset(paths), holder)
            self._write_row(
                "set-tip", "INSERT INTO sync(id,tip,style_branch,synced_at) VALUES (1,?,?,?) "
                + "ON CONFLICT(id) DO UPDATE SET tip=excluded.tip,"
                + "style_branch=COALESCE(NULLIF(excluded.style_branch,''),sync.style_branch),synced_at=excluded.synced_at",
                (commit, style_branch or "", _now()),
            )
            if updates is not None:
                for identity, plan in cast(list[tuple[str, dict[str, object]]], updates):
                    self._save_reservation(identity, self._decode_reservation(plan))
            else:
                for ticket in self.open_tickets():
                    previous = self.open_ticket_reservation(ticket)
                    updated = self._reserve_references(previous, frozenset({commit}))
                    if updated != previous:
                        self._store_reservation_update(ticket, previous, updated)
            self._check_ticket_pipelines()

    def ensure_synced_tip(self, tip: str, style_branch: str) -> None:
        """Initialize a production at its style branch tip without rewriting an exact match."""
        if self._ticket_writer is not None:
            self._sync_tip(tip, style_branch, ensure=True)
            return
        style_branch = "refs/heads/" + style_branch.removeprefix("refs/heads/")
        sync = cast(list[tuple[str, str]], self._connection.execute("SELECT tip,style_branch FROM sync WHERE id=1").fetchall())
        if not sync or sync[0] != (tip, style_branch):
            self.set_tip(tip, style_branch)
        else:
            _check_ref_format(self.repo, style_branch)

    def synced_at(self) -> datetime:
        rows = cast(list[tuple[str]], self._connection.execute("SELECT synced_at FROM sync WHERE id=1").fetchall())
        if not rows:
            raise LedgerError("no synced tip; run set-tip first")
        return datetime.fromisoformat(rows[0][0])

    def _ticket(self, ticket_id: str) -> TicketRecord:
        rows = cast(list[tuple[str, str, TicketKind, str, str, str, str, str, str, str, TicketState, str, str, str, str, str, str, str, str]],
                    self._connection.execute("SELECT id,unit,kind,family,rule,crate,files,sites,rules,rule_blobs,state,branch,checkpoint,created_at,updated_at,base,proposal,cells,finding_ids FROM tickets WHERE id=?", (ticket_id,)).fetchall())
        if not rows:
            raise LedgerError(f"unknown ticket {ticket_id}")
        row = rows[0]
        widened = cast(list[tuple[str, str, str, str]], self._connection.execute(
            "SELECT path,reason,widened_by,widened_at FROM ticket_widened_paths WHERE ticket=? ORDER BY path",
            (ticket_id,),
        ).fetchall())
        yielded = cast(list[tuple[str, str]], self._connection.execute(
            "SELECT path,recorded_at FROM ticket_yields WHERE ticket=? ORDER BY path", (ticket_id,),
        ).fetchall())
        removed = sorted((judgment.rule, judgment.path, judgment.commit) for judgment in self.latest_ticket_judgments(ticket_id)
                         if judgment.verdict == "removed")
        return {
            "id": row[0], "unit": row[1], "kind": row[2], "family": row[3], "rule": row[4], "crate": row[5],
            "files": cast(list[str], json.loads(row[6])), "sites": cast(list[dict[str, object]], json.loads(row[7])),
            "rules": cast(list[str], json.loads(row[8])), "rule_blobs": cast(dict[str, str], json.loads(row[9])),
            "state": row[10], "branch": row[11], "checkpoint": row[12], "created_at": row[13], "updated_at": row[14],
            "base": row[15], "proposal": row[16], "cells": cast(list[list[str]], json.loads(row[17])),
            "finding_ids": cast(list[str], json.loads(row[18])),
            "widened": tuple(WidenedPath(path=path, reason=reason, widened_by=by, widened_at=at)
                             for path, reason, by, at in widened),
            "yielded": tuple(YieldedPath(path=path, yielded_at=at) for path, at in yielded),
            "removed": tuple(removed_cell(ticket_id, rule, path, commit) for rule, path, commit in removed),
        }

    def ticket_get(self, ticket_id: str) -> TicketRecord:
        """Read a ticket by its global id."""
        return self._ticket(ticket_id)

    def _check_pin(self, ticket: str, rule: str, rule_blob: str) -> str:
        if self._ticket_writer is not None:
            definition = self._component_rule(rule)
            return self._record_pin(self._ticket_writer, ticket, definition, rule_blob)
        rows = cast(list[tuple[str, str]], self._connection.execute(
            "SELECT rule_blobs,state FROM tickets WHERE id=?", (ticket,)).fetchall())
        if rows:
            pins = cast(dict[str, str], json.loads(rows[0][0]))
            if rows[0][1] in FINAL_TICKET_STATES:
                raise LedgerError(f"{ticket}: cannot judge from {rows[0][1]}")
            if rule not in pins:
                raise LedgerError(f"{ticket}: rule {rule} is outside the ticket")
            definition = self._component_rule(rule)
            if rule_blob and rule_blob != pins[rule]:
                if not rule_catalog.judged_text_unchanged(rule_blob, definition, compared_blob=pins[rule]):
                    raise LedgerError(f"{ticket}: rule blob for {rule} differs from ticket pin {pins[rule]}")
            rule_blob = rule_blob or pins[rule]
            if not rule_catalog.judged_text_unchanged(pins[rule], definition):
                raise LedgerError(f"{ticket}: rule body changed for {rule}; ordinary refill must judge it again")
        if not rule_blob:
            raise LedgerError(f"{rule}: --rule-blob is required without a ledger ticket")
        if not rule_catalog.judged_text_unchanged(rule_blob, self._component_rule(rule)):
            raise LedgerError(f"{ticket}: rule body changed for {rule}; ordinary refill must judge it again")
        return rule_blob

    def _write_rust_ticket(self, action: str, request: dict[str, object] | tuple[str, ...]) -> dict[str, object]:
        try:
            if self._ticket_writer is None:
                self._ticket_writer = style_reader.TicketWriter(self._connection)
            return self._ticket_writer.write(action, request)
        except (OSError, sqlite3.Error, style_reader.ReaderError, ValueError) as error:
            raise LedgerError(str(error)) from error

    def _apply_rust_ticket(self, action: str, request: dict[str, object]) -> None:
        if self._write_rust_ticket(action, request) != {"status": "applied"}:
            raise LedgerError(f"cargo style ticket {action} did not apply the checked change")

    def _ensure_rust_ticket(self, action: str, request: dict[str, object] | tuple[str, ...]) -> None:
        if self._write_rust_ticket(action, request) not in ({"status": "applied"}, {"status": "matching"}):
            raise LedgerError(f"cargo style ticket {action} did not confirm the change")

    def _rule_facts(self) -> list[tuple[str, str, str]]:
        return [(item.rule_id, item.tier, item.candidates.surface if item.candidates else "") for item in self._catalog]

    def _ticket_definitions(self, names: list[str]) -> dict[str, Rule]:
        if self._ticket_writer is None:
            return {name: self._component_rule(name) for name in names}
        selected = cast(list[tuple[int, Tier]], _decision(self._ticket_writer, "record-rules", names, self._rule_facts()))
        return {name: replace(self._catalog[index], rule_id=name, tier=tier)
                for name, (index, tier) in zip(names, selected, strict=True)}

    @_ticket_operation("add")
    def ticket_add(
        self, id: str, unit: str, kind: TicketKind, family: str, crate: str,
        files: list[str], rules: list[str], rule: str = "", sites: list[dict[str, object]] | None = None,
        proposal: str = "", cells: tuple[tuple[str, str], ...] = (),
        finding_ids: tuple[str, ...] = (),
        *, batch_owner: BatchOwner | UnbatchedTicket = UNBATCHED_TICKET,
        proposals: tuple[Path, ...] = (),
    ) -> None:
        holder = self.unit_row(unit)
        writer = self._ticket_writer
        combined = False
        if writer is None:
            if holder.kind == "showrunner" and (kind != "proposal" or not isinstance(batch_owner, BatchOwner)):
                raise LedgerError("a showrunner holds only bulk proposal tickets")
            unit = str(holder.id)
            if kind == "listed" and (not rule or rule not in rules or rule.endswith("#uncovered")):
                raise LedgerError(f"{id}: listed ticket requires its canonical rule in rules")
            if kind != "listed" and rule:
                raise LedgerError(f"{id}: rule is for listed tickets only")
            if kind == "read" and sites:
                raise LedgerError(f"{id}: sites are for listed or structure tickets only")
            if not rules:
                raise LedgerError(f"{id}: ticket must cover at least one rule")
            if cells and kind != "structure":
                raise LedgerError(f"{id}: explicit cells are for structure tickets only")
            cells = tuple((rule_id, self._path(path)) for rule_id, path in cells)
            if any(cell[0] not in rules for cell in cells):
                raise LedgerError(f"{id}: cell rule is outside ticket rules")
            finding_ids = tuple(sorted(set(finding_ids)))
            files = [self._path(path) for path in files]
            crate = self._path(crate)
        else:
            unit = str(holder.id)
            finding_ids = tuple(sorted(set(finding_ids)))
        decisions = tuple(sorted(set((Path(proposal), *proposals)))) if proposal else ()

        fields: dict[str, object] = {
            "id": id, "unit": unit, "kind": kind, "family": family, "member": crate,
            "files": json.dumps(files), "rules": json.dumps(rules), "rule": rule,
            "sites": json.dumps(sites or []), "cells": json.dumps(cells),
            "proposal": proposal, "decisions": [str(path) for path in decisions],
            "batch": batch_owner.batch if isinstance(batch_owner, BatchOwner) else None,
            "finding_ids": json.dumps(finding_ids),
        } if self._ticket_writer is not None else {}

        def draft(texts: list[PinnedRuleText], stamp: str) -> dict[str, object]:
            return {
                **fields, "recorded_at": stamp,
                "pins": [{"rule": pin.rule_id, "blob": pin.blob, "text": list(pin.text)} for pin in texts],
                "rule_blobs": json.dumps({pin.rule_id: pin.blob for pin in texts}, sort_keys=True),
            }

        if writer is not None:
            combined = bool(_decision(writer, "record-draft", draft([], ""), holder.kind == "showrunner"))
            cells = tuple((name, str(PurePosixPath(path))) for name, path in cells)
            files = [str(PurePosixPath(path)) for path in files]
            crate = str(PurePosixPath(crate))
            fields.update(files=json.dumps(files), cells=json.dumps(cells), member=crate)

        def added() -> bool:
            """Whether the ticket exists with these fields; refuses other fields, or findings a proposal cannot build."""
            if self._ticket_writer is not None:
                if _decision(self._ticket_writer, "add", draft([], ""), bool(proposals)):
                    return True
                if combined:
                    snapshot = self._tip(self.synced_commit(), facts=TipFacts.ON_DEMAND)
                    families = {name: item.family or "" for name, item in self._ticket_definitions(rules).items()}
                    _ = _decision(self._ticket_writer, "add-scope", id, finding_ids, snapshot.crate_dirs,
                                  families, crate, family)
                return False
            exists = cast(list[tuple[str]], self._connection.execute("SELECT id FROM tickets WHERE id=?", (id,)).fetchall())
            if exists:
                previous = self._ticket(id)
                if self.ticket_batch_owner(id) != batch_owner:
                    raise LedgerError(f"{id}: ticket already exists with a different batch owner")
                if self.ticket_proposals(id) != decisions:
                    raise LedgerError(f"{id}: ticket already exists with different proposal decisions")
                if (previous["unit"], previous["kind"], previous["family"], previous["crate"], previous["files"], previous["rules"], previous["rule"], previous["sites"], previous["proposal"], previous["cells"], previous["finding_ids"]) != (unit, kind, family, crate, files, rules, rule, sites or [], proposal, [list(cell) for cell in cells], list(finding_ids)):
                    raise LedgerError(f"{id}: ticket already exists in state {previous['state']} with different fields")
                return True
            if not TICKET_NUMBER.fullmatch(id):
                raise LedgerError(f"{id}: ticket id must be a positive decimal number")
            if self._connection.execute("SELECT 1 FROM tickets WHERE id GLOB '*[^0-9]*' LIMIT 1").fetchone():
                raise LedgerError("legacy ticket ids remain; run migrate-staff-ids before creating tickets")
            if kind == "proposal":
                findings = tuple(self._held(finding_id) for finding_id in finding_ids)
                if not proposal or not findings:
                    raise LedgerError(f"{id}: proposal requires filed findings")
                for finding in findings:
                    if not isinstance(finding.state, Filed) or finding.state.proposal not in decisions:
                        raise LedgerError(f"{id}: proposal requires filed findings; {finding.finding_id} is not filed to {proposal}")
                    if isinstance(finding.build_ticket, BuildTicket):
                        owner = self._ticket(finding.build_ticket.ticket)
                        if owner["state"] not in FINAL_TICKET_STATES:
                            raise LedgerError(f"{finding.finding_id}: build ticket {owner['id']} already holds finding")
                if {finding.state.proposal for finding in findings if isinstance(finding.state, Filed)} != set(decisions):
                    raise LedgerError(f"{id}: each proposal decision must hold a ticket finding")
                if set(files) != {finding.path for finding in findings} or set(rules) != {finding.rule for finding in findings}:
                    raise LedgerError(f"{id}: proposal files and rules must match its filed findings")
                if len(decisions) > 1:
                    snapshot = self._tip(self.synced_commit(), facts=TipFacts.ON_DEMAND)
                    if any(snapshot.crate(finding.path) != crate or self._component_rule(finding.rule).family != family
                           for finding in findings):
                        raise LedgerError(f"{id}: combined decisions must share one family and crate")
            elif proposal or finding_ids or proposals:
                raise LedgerError(f"{id}: proposal findings are for proposal tickets only")
            return False

        def attempt() -> None:
            if added():
                return
            # Pin the rule texts before the write lock; under the lock the ticket checks run again.
            self._catalog = self._load_rules()
            definitions = self._ticket_definitions(rules)
            texts: list[PinnedRuleText] = []
            for rule_id, definition in definitions.items():
                text = definition.path.read_bytes()
                hashed = git_blob_id(text)
                if writer is None and hashed != definition.blob:
                    raise ChangedBeforeLock(f"{rule_id}: rule changed while pinning; rerun")
                texts.append(PinnedRuleText(rule_id, hashed, text))
            if writer is not None:
                changed = _decision(writer, "record-pins", [(pin.rule_id, definitions[pin.rule_id].blob, pin.blob) for pin in texts])
                if changed is not None:
                    raise ChangedBeforeLock(style_reader.json_text(changed))
            with self._write_transaction(immediate=True):
                if (writer is None or combined) and added():
                    return
                if self._ticket_source is style_config.ReaderSource.RUST:
                    result = self._write_rust_ticket("add", draft(texts, _now()))
                    if result.get("status") not in ("queued", "matching"):
                        raise LedgerError(f"{id}: unexpected cargo style ticket add result")
                    return
                _ = self._connection.executemany(
                    "INSERT INTO rule_texts VALUES (?,?) ON CONFLICT(blob) DO NOTHING", [(pin.blob, pin.text) for pin in texts],
                )
                pins = {pin.rule_id: pin.blob for pin in texts}
                now = _now()
                _ = self._connection.execute(
                    "INSERT INTO tickets(id,unit,kind,family,rule,crate,files,sites,rules,rule_blobs,state,branch,checkpoint,created_at,updated_at,proposal,cells,finding_ids) "
                    + "VALUES (?,?,?,?,?,?,?,?,?,?,'queued','','',?,?,?,?,?)",
                    (id, unit, kind, family, rule, crate, json.dumps(files), json.dumps(sites or []),
                     json.dumps(rules), json.dumps(pins, sort_keys=True), now, now, proposal, json.dumps(cells), json.dumps(finding_ids)),
                )
                _ = self._connection.executemany("INSERT INTO ticket_proposals VALUES (?,?)",
                                                 [(id, str(decision)) for decision in decisions])
                if isinstance(batch_owner, BatchOwner):
                    _ = self._connection.execute(
                        "INSERT INTO ticket_batch_owners VALUES (?,?)", (id, batch_owner.batch),
                    )
                for finding_id in finding_ids:
                    _ = self._connection.execute(
                        "UPDATE held_findings SET build_ticket=?,updated_at=? WHERE finding_id=?", (id, now, finding_id),
                    )

        retry_on_change(attempt)

    def ticket_batch_owner(self, id: str) -> BatchOwner | UnbatchedTicket:
        rows = cast(list[tuple[str]], self._connection.execute(
            "SELECT batch FROM ticket_batch_owners WHERE ticket=?", (id,),
        ).fetchall())
        return BatchOwner(rows[0][0]) if rows else UNBATCHED_TICKET

    def pinned_rule_texts(self, ticket_id: str) -> tuple[PinnedRuleText, ...]:
        if self._ticket_writer is not None:
            rows = cast(list[tuple[str, str, str | list[int]]], _decision(self._ticket_writer, "texts", ticket_id))
            return tuple(PinnedRuleText(name, blob, content.encode() if isinstance(content, str) else bytes(content))
                         for name, blob, content in rows)
        ticket = self._ticket(ticket_id)
        texts: list[PinnedRuleText] = []
        for rule_id in ticket["rules"]:
            blob = ticket["rule_blobs"][rule_id]
            rows = cast(list[tuple[bytes]], self._connection.execute(
                "SELECT text FROM rule_texts WHERE blob=?", (blob,),
            ).fetchall())
            if not rows:
                raise LedgerError(f"{ticket_id}: no pinned text for {blob}")
            texts.append(PinnedRuleText(rule_id, blob, rows[0][0]))
        return tuple(texts)

    def _shared_read(self, selection: object) -> object:
        if self._ticket_writer is None:
            raise LedgerError("a shared ticket read requires the Rust ticket writer")
        return _decision(self._ticket_writer, "shared", selection)

    def _ticket_list(self, selection: object) -> tuple[TicketRecord, ...]:
        rows = cast(list[str], self._shared_read(selection))
        tickets = [cast(TicketRecord, json.loads(row)) for row in rows]
        for ticket in tickets:
            ticket["widened"] = tuple(ticket["widened"])
            ticket["yielded"] = tuple(ticket["yielded"])
            ticket["removed"] = tuple(ticket["removed"])
        return tuple(tickets)

    def queued_tickets(self, unit: str) -> tuple[TicketRecord, ...]:
        unit = str(self.unit_row(unit).id)
        if self._ticket_source is style_config.ReaderSource.RUST:
            return self._ticket_list({"queued": unit})
        rows = cast(list[tuple[str]], self._connection.execute(
            "SELECT id FROM tickets WHERE unit=? AND state='queued' ORDER BY created_at,id", (unit,),
        ).fetchall())
        return tuple(self._ticket(row[0]) for row in rows)

    def last_issued_ticket_kind(self, unit: str) -> TicketKind | NoIssuedTicket:
        """Read the kind of the last ticket assigned to the unit."""
        unit = str(self.unit_row(unit).id)
        if self._ticket_source is style_config.ReaderSource.RUST:
            kind = cast(TicketKind | None, self._shared_read({"last_issued": unit}))
            return NoIssuedTicket() if kind is None else kind
        # A predecessor can merge after its successor starts. Read the predecessors in one pass.
        rows = cast(list[tuple[TicketKind]], self._connection.execute(
            "SELECT kind FROM tickets WHERE unit=? AND branch!='' AND id NOT IN ("
            + "SELECT p.predecessor FROM ticket_predecessors p JOIN tickets s ON s.id=p.ticket "
            + "WHERE s.unit=? AND s.branch!='') "
            + "ORDER BY updated_at DESC, CAST(id AS INTEGER) DESC LIMIT 1", (unit, unit),
        ).fetchall())
        return rows[0][0] if rows else NoIssuedTicket()

    def staff_resolver(self) -> session_staff.RowResolver:
        """Share one staff snapshot across the ledger command."""
        if self._staff_resolver is None:
            self._staff_resolver = session_staff.RowResolver(staff.snapshot())
        return self._staff_resolver

    def unit_row(self, reference: str) -> staff.StaffRow:
        """Resolve a ticket holder through the staff join."""
        return ticket_holder(reference, self.staff_resolver().record)

    def bulk_holder(self) -> staff.StaffRow:
        """Resolve the style production's showrunner through the command's staff resolver."""
        from scripts.production.production_doc import Refusal, production_field
        from scripts.agents import remote

        resolver = self.staff_resolver()
        common = self.git_common_directory(self.repo)
        holders: list[staff.StaffRow] = []
        candidates: list[tuple[str, str, str]] = []
        for row in resolver.record.find(kind="showrunner"):
            if not isinstance(row.doc, staff.LiveDoc) or row.doc.machine != remote.local_machine():
                continue
            document = resolver.production_doc(row)
            if not isinstance(document, session_staff.ProductionDoc):
                raise LedgerError(f"{row.name}: the production document is unavailable")
            try:
                kind = production_field(document.path.read_text().splitlines(), "Kind")
            except Refusal:
                continue
            if self._ticket_writer is not None:
                root = str(self.git_common_directory(document.path.parent)) if kind == "style" else ""
                candidates.append((str(row.id), kind, root))
            elif kind == "style" and self.git_common_directory(document.path.parent) == common:
                holders.append(row)
        if self._ticket_writer is not None:
            return self.unit_row(text(_decision(self._ticket_writer, "staff-bulk", str(common), candidates)))
        if len(holders) != 1:
            raise LedgerError("the style production's showrunner ownership is unavailable or ambiguous")
        return holders[0]

    def unit_name(self, reference: str) -> str:
        return self.unit_row(reference).name

    def migrate_staff_ids(self, *, references: tuple[Path, ...] = (),
                          stop_after_first: bool = False) -> tuple[str, ...]:
        """Publish ticket references before replacing ledger keys; never change staff."""
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            return self._migrate_staff_ids(references, stop_after_first)

    def _staff_owners(self, writer: style_reader.TicketWriter, record: staff.StaffSnapshot, report: bool) -> dict[str, str]:
        from scripts.production import unit_names

        members = [{"id": row.id, "session": row.current_session, "name": row.name, "kind": row.kind,
                    "legacy": row.awaits_legacy_removal} for row in record.rows]
        choices = cast(list[tuple[str, str, str]], _decision(writer, "staff-owners", members))
        owners: dict[str, str] = {}
        for reference, status, identity in choices:
            if status == "owner":
                owners[reference] = identity
                continue
            if status in ("bulk", "missing", "ambiguous"):
                _ = unit_names.name(reference)
            try:
                if status == "bulk":
                    owners[reference] = str(self.bulk_holder().id)
                    continue
                if status == "ambiguous":
                    raise LedgerError(f"{reference}: no unique staff entry")
                raise LedgerError(f"{reference}: staff ticket ownership is unavailable")
            except (LedgerError, staff.StaffUnreadable) as error:
                owners[reference] = identity
                if report:
                    print(f"anomaly: {reference}: " + " ".join(str(error).splitlines()))
        return owners

    def _migration_owners(self, *, report: bool = True) -> dict[str, str]:
        """Resolve proven legacy owners and keep unavailable owner text unchanged."""
        record = self.staff_resolver().record
        owners: dict[str, str] = {}
        writer = self._ticket_writer
        if writer is not None:
            return self._staff_owners(writer, record, report)
        rows = cast(list[tuple[str, int, int]], self._connection.execute(
            "SELECT t.unit,count(*),count(b.ticket) FROM tickets t "
            + "LEFT JOIN ticket_batch_owners b ON b.ticket=t.id GROUP BY t.unit",
        ).fetchall())
        references = {reference: count == batched for reference, count, batched in rows}
        for table in ("sync_waits", "rule_candidates"):
            for (reference,) in cast(list[tuple[str]], self._connection.execute(
                    f'SELECT DISTINCT unit FROM "{table}"').fetchall()):
                _ = references.setdefault(reference, False)
        for reference, bulk_label in references.items():
            row = record.by_member_reference(reference)
            try:
                if row is None:
                    found = session_staff.unit_match(session_staff.ObservedUnit(reference), record)
                    row = found.row if isinstance(found, session_staff.MemberFound) else None
                if row is None and bulk_label:
                    row = self.bulk_holder()
                if row is None or row.kind not in ("unit", "showrunner"):
                    raise LedgerError(f"{reference}: staff ticket ownership is unavailable")
            except (LedgerError, staff.StaffUnreadable) as error:
                reason: str | None = str(error)
            else:
                reason = None
            owners[reference] = str(row.id) if row and reason is None else reference
            if report and reason is not None:
                print(f"anomaly: {reference}: " + " ".join(reason.splitlines()))
        return owners

    def _migrate_staff_ids(self, references: tuple[Path, ...], stop_after_first: bool) -> tuple[str, ...]:
        # A migration cannot reuse ownership from before a clear or a rename.
        self._staff_resolver = None
        writer = self._ticket_writer
        updates: list[tuple[str, str]] = []
        phases: list[tuple[str, str]] = []
        revision = 0
        if writer is not None:
            owners = self._migration_owners()
            changed, pairs, updates, number, tickets, revision, phases = cast(
                tuple[bool, list[tuple[str, str]], list[tuple[str, str]], str, list[tuple[str, str]], int, list[tuple[str, str]]],
                _decision(writer, "staff-plan", owners))
            highest = int(number)
            if not changed:
                return ()
            identities = dict(pairs)
        else:
            tickets = cast(list[tuple[str, str]], self._connection.execute(
                "SELECT id,unit FROM tickets ORDER BY created_at,id",
            ).fetchall())
            highest = max((int(ticket[0]) for ticket in tickets if TICKET_NUMBER.fullmatch(ticket[0])), default=0)
            counter = cast(tuple[int], self._connection.execute("SELECT value FROM ticket_counter WHERE id=1").fetchone())
            highest = max(highest, counter[0])
            identities = dict[str, str]()
            owners = self._migration_owners()
            for identity, _owner in tickets:
                if not TICKET_NUMBER.fullmatch(identity):
                    highest += 1
                    identities[identity] = str(highest)
            groups: dict[str, list[str]] = {}
            for ticket, batch in cast(list[tuple[str, str]], self._connection.execute(
                    "SELECT ticket,batch FROM bulk_workspace_tickets").fetchall()):
                groups.setdefault(batch, []).append(ticket)
            batches = {batch: min(identities.get(ticket, ticket) for ticket in members)
                       for batch, members in groups.items()}
            if (not identities and all(old == new for old, new in owners.items())
                    and all(old == new for old, new in batches.items())):
                return ()
            updates = [(identities.get(ticket, ticket), batches[batch])
                       for batch, members in groups.items() for ticket in members]
        changes: list[str] = []
        paths = set(references)
        if writer is not None:
            scan, targets = cast(tuple[bool, list[str]], _decision(
                writer, "staff-sources", bool(identities), bool(references), list(owners.values())))
        else:
            scan = bool(identities)
            targets = [] if references else sorted(set(owners.values()))
        if scan:
            from scripts.direct import phase_reservation

            if writer is None:
                phases = cast(list[tuple[str, str]], self._connection.execute(
                    "SELECT DISTINCT reservation_session_dir,reservation_phase FROM tickets "
                    + "WHERE reservation_session_dir!=''").fetchall())
            for session_dir, phase in phases:
                path = phase_reservation.phase_directory(Path(session_dir), phase) / phase_reservation.STATE_FILE
                if path.exists():
                    paths.add(path)
            # These files belong to this ledger, rather than a guessed unit folder.
            paths.update((self.database.parent / "bulk_review").glob("*.json"))
            if targets:
                from scripts.agents import remote
                from scripts.production import unit_config

                for identity in targets:
                    if self.staff_resolver().record.by_id(staff.StaffId(identity)) is None:
                        continue
                    row = self.unit_row(identity)
                    resolver = self.staff_resolver()
                    production = (row.kind == "showrunner" if writer is None else
                                  _decision(writer, "staff-kind", row.kind) == "production")
                    if production:
                        document = resolver.production_doc(row)
                        if writer is not None:
                            _ = _decision(writer, "staff-location", row.name, remote.local_machine(),
                                          document.machine if isinstance(document, session_staff.ProductionDoc) else "",
                                          "" if isinstance(document, session_staff.ProductionDoc) else str(document))
                            document = cast(session_staff.ProductionDoc, document)
                        elif not isinstance(document, session_staff.ProductionDoc):
                            raise LedgerError(f"{row.name}: migration references unavailable: {document}")
                        elif document.machine != remote.local_machine():
                            raise LedgerError(f"{row.name}: migrate references on {document.machine}")
                        paths.add(document.path)
                        for line in _git(self.repo, "worktree", "list", "--porcelain").splitlines():
                            if line.startswith("worktree "):
                                intent = Path(_git(Path(line.removeprefix("worktree ")), "rev-parse",
                                                   "--path-format=absolute", "--git-path", "style-batch-intent.json"))
                                if intent.exists():
                                    paths.add(intent)
                        continue
                    tree = resolver.unit_worktree(row)
                    config = resolver.unit_config(row)
                    if writer is not None:
                        available = isinstance(tree, (staff.PresentWorktree, staff.RemovedWorktree))
                        _ = _decision(writer, "staff-location", row.name, remote.local_machine(),
                                      tree.machine if isinstance(tree, (staff.PresentWorktree, staff.RemovedWorktree)) else "",
                                      "no worktree" if not available else
                                      "" if isinstance(config, unit_config.UnitConfig) else str(config))
                        tree = cast(staff.PresentWorktree | staff.RemovedWorktree, tree)
                        config = cast(unit_config.UnitConfig, config)
                    elif not isinstance(tree, (staff.PresentWorktree, staff.RemovedWorktree)):
                        raise LedgerError(f"{row.name}: migration references unavailable: no worktree")
                    elif tree.machine != remote.local_machine():
                        raise LedgerError(f"{row.name}: migrate references on {tree.machine}")
                    elif not isinstance(config, unit_config.UnitConfig):
                        raise LedgerError(f"{row.name}: migration references unavailable: {config}")
                    if isinstance(config.plan, unit_config.PlanFile):
                        paths.add(tree.path / config.plan.path)
                    intent = Path(_git(tree.path, "rev-parse", "--path-format=absolute", "--git-path", "style-batch-intent.json"))
                    if intent.exists():
                        paths.add(intent)
        pattern = (re.compile(r"(?<![\w-])(?:" + "|".join(re.escape(key) for key in sorted(identities, key=len, reverse=True))
                              + r")(?![\w-])") if writer is None and identities else None)
        for path in sorted(paths):
            original = path.read_text(encoding="utf-8")
            target = path
            review = path.parent == self.database.parent / "bulk_review"
            if writer is not None:
                publish, content, stem = cast(tuple[bool, str, str], _decision(
                    writer, "staff-reference", identities, original, review, path.stem))
                if stem != path.stem:
                    target = path.with_stem(stem)
            else:
                content = pattern.sub(lambda match: identities[match.group()], original) if pattern is not None else original
                if review and path.stem in identities:
                    target = path.with_stem(identities[path.stem])
                publish = content != original or target != path
            if publish:
                self._check_migration_owners(owners)
                if writer is not None:
                    existing = target.read_text(encoding="utf-8") if target.exists() else None
                    write = bool(_decision(writer, "staff-target", str(target), content, existing, target != path))
                else:
                    if target != path and target.exists() and target.read_text(encoding="utf-8") != content:
                        raise LedgerError(f"{target}: migration target has different content")
                    write = not target.exists() or target.read_text(encoding="utf-8") != content
                if write:
                    write_text_atomic(target, content)
                if target != path:
                    from scripts.lib.atomic_file import sync_folder

                    path.unlink()
                    sync_folder(path.parent)
                changes.append(str(path))
                if stop_after_first:
                    return tuple(changes)
        self._check_migration_owners(owners)
        with self._connection:
            _ = self._connection.execute("PRAGMA defer_foreign_keys=ON")
            if writer is not None:
                _ = _decision(writer, "staff-current", tickets)
                if highest > 2**63 - 1:
                    raise OverflowError("Python int too large to convert to SQLite INTEGER")
                self._apply_rust_ticket("migrate-staff", {
                    "revision": revision, "owners": list(owners.items()), "identities": list(identities.items()),
                    "batches": updates, "highest": highest,
                })
                return (*changes, str(self.database))
            if cast(list[tuple[str, str]], self._connection.execute(
                    "SELECT id,unit FROM tickets ORDER BY created_at,id").fetchall()) != tickets:
                raise LedgerError("tickets changed; rerun the migration")
            tables = cast(list[tuple[str]], self._connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'",
            ).fetchall())
            for (table,) in tables:
                quoted = '"' + table.replace('"', '""') + '"'
                columns = cast(list[tuple[int, str]], self._connection.execute(f"PRAGMA table_info({quoted})").fetchall())
                for column in (entry[1] for entry in columns):
                    if column == "unit" and table in ("tickets", "sync_waits", "rule_candidates"):
                        mapping = owners
                    elif (column in ("ticket", "build_ticket", "predecessor", "successor")
                          or (table == "tickets" and column == "id")
                          or (table == "bulk_workspace_tickets" and column == "batch")):
                        mapping = identities
                    else:
                        continue
                    for old, new in mapping.items():
                        if old != new:
                            _ = self._connection.execute(f'UPDATE {quoted} SET "{column}"=? WHERE "{column}"=?', (new, old))
            for ticket, batch in updates:
                _ = self._connection.execute("UPDATE bulk_workspace_tickets SET batch=? WHERE ticket=? AND batch!=?",
                                             (batch, ticket, batch))
            _ = self._connection.execute("UPDATE ticket_counter SET value=max(value,?) WHERE id=1", (highest,))
            for old, new in identities.items():
                _ = self._connection.execute(
                    "UPDATE held_findings SET waived_by=? WHERE waived_by=? AND waive_provenance='unit'", (new, old),
                )
        changes.append(str(self.database))
        return tuple(changes)

    def _check_migration_owners(self, owners: Mapping[str, str]) -> None:
        self._staff_resolver = None
        current = self._migration_owners(report=False)
        if self._ticket_writer is not None:
            _ = _decision(self._ticket_writer, "staff-ownership", owners, current)
        elif current != owners:
            raise LedgerError("staff ownership changed; rerun the migration")

    def next_ticket_id(self) -> str:
        """Reserve one number across every unit in this ledger."""
        with self._write_transaction(immediate=True):
            if self._ticket_source is style_config.ReaderSource.RUST:
                result = self._write_rust_ticket("reserve-id", {})
                identity = result.get("id")
                if result.get("status") != "reserved" or not isinstance(identity, str) or not TICKET_NUMBER.fullmatch(identity):
                    raise LedgerError("unexpected cargo style ticket reserve-id result")
                return identity
            if self._connection.execute("SELECT 1 FROM tickets WHERE id GLOB '*[^0-9]*' LIMIT 1").fetchone():
                raise LedgerError("legacy ticket ids remain; run migrate-staff-ids before creating tickets")
            row = cast(tuple[int], self._connection.execute(
                "UPDATE ticket_counter SET value=max(value,coalesce((SELECT max(cast(id AS INTEGER)) "
                + "FROM tickets WHERE id NOT GLOB '*[^0-9]*' AND id!=''),0))+1 WHERE id=1 RETURNING value",
            ).fetchone())
        return str(row[0])

    def _ticket_cells(self, ticket: TicketRecord) -> frozenset[tuple[str, str]]:
        """The rule and path cells the ticket owns, less the paths it yielded."""
        yielded = {yielded["path"] for yielded in ticket["yielded"]}
        if ticket["cells"]:
            return frozenset((rule, path) for rule, path in ticket["cells"] if path not in yielded)
        paths = [ticket["crate"]] if ticket["kind"] == "structure" else ticket["files"]
        rules = [ticket["rule"]] if ticket["kind"] == "listed" else ticket["rules"]
        return frozenset((rule, path) for rule in rules for path in paths if path not in yielded)

    def unjudged_ticket_cells(self, id: str, tip: str, exists: Callable[[str], bool]) -> tuple[UnjudgedTicketCell, ...]:
        """The cells the ticket owns with no verdict of the ticket at tip. A proposal ticket owns none.

        A cell with a removed row of any ticket is judged by a row of this ticket while exists says nothing is at its path.
        A file there again is a new cell: the removals of every ticket in tip set the boundary, as coverage reads them, and
        only a row of this ticket after them judges it (_rows_after_removals).
        """
        ticket = self._ticket(id)
        if self._ticket_writer is not None:
            cells = cast(list[tuple[str, str, int, int, object]], _decision(self._ticket_writer, "checkpoint", {"missing": id}))
            paths = dict.fromkeys(path for _, path, _, removed, _ in cells if removed)
            gaps = self._history(self._ticket_writer, {"gaps": {
                "tip": tip, "cells": cells, "present": [path for path in paths if exists(path)]}})
            return tuple(UnjudgedTicketCell(rule, path) for rule, path in cast(list[tuple[str, str]], gaps))
        if ticket["kind"] == "proposal":
            return ()
        unjudged: list[UnjudgedTicketCell] = []
        commit = ""
        for rule, path in sorted(self._ticket_cells(ticket)):
            rows = self._judgments(rule, path)
            judged = any(row.ticket == id for row in rows)
            if any(row.verdict == "removed" for row in rows) and exists(path):
                if not commit:
                    commit = _git(self.repo, "rev-parse", "--verify", f"{tip}^{{commit}}")
                judged = any(row.ticket == id and row.verdict != "removed" for row in self._rows_after_removals(rows, commit))
            if not judged:
                unjudged.append(UnjudgedTicketCell(rule, path))
        return tuple(unjudged)

    def finding_needs(self, finding_id: str, *, acquired_only: bool = False, _computed: tuple[str, ...] = ()) -> tuple[str, ...]:
        """Return paths the finding needs for selection and yield, or the paths it holds for edits."""
        if self._ticket_writer is not None and not acquired_only and self._maintaining_findings:
            request = self._finding_results().facts.rust
            assert request is not None
            return tuple(cast(list[str], request("lookup-footprint-paths", finding_id, _computed)))
        if self._ticket_writer is not None:
            return tuple(cast(list[str], _decision(self._ticket_writer, "reservation-finding-paths",
                                                    finding_id, acquired_only, _computed)))
        query = "SELECT path FROM finding_needs WHERE finding_id=:id"
        if not acquired_only:
            query += " UNION SELECT path FROM blocked_finding_needs WHERE finding_id=:id"
        rows = cast(list[tuple[str]], self._connection.execute(query + " ORDER BY path", {"id": finding_id}).fetchall())
        needs = tuple(path for path, in rows)
        return tuple(dict.fromkeys((*_computed, *needs))) if _computed else needs

    def finding_need(self, finding_id: str, path: str) -> None:
        """Record an edit path and acquire it if the finding's assigned ticket can hold it."""
        if self._ticket_writer is None:
            path = self._path(path)
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            if self._ticket_writer is not None:
                decision = cast(tuple[str, bool, str | None, dict[str, object] | None] | None,
                                _decision(self._ticket_writer, "reservation-need", finding_id, path))
                if decision is None:
                    return
                path, blocked, unit, data = decision
                encoded = self._reservation_json(self._decode_reservation(data)) if data is not None else None
                self._apply_rust_ticket("finding-need", {
                    "revision": self.revision(), "identity": finding_id, "path": path,
                    "blocked": blocked, "recorded_at": _now(), "plan": encoded,
                })
                if unit is not None:
                    self._check_ticket_pipelines(unit)
                return
            finding = self._held(finding_id)
            ticket = self._ticket(finding.build_ticket.ticket) if isinstance(finding.build_ticket, BuildTicket) else NoBuildTicket()
            if not isinstance(ticket, NoBuildTicket):
                self._check_publication_mutation(ticket["id"])
            entry = ReservedPath(path, ReservationRole.NEED)
            try:
                self._check_reservation_overlap(ticket, TicketReservation(frozenset({entry})), include_same_unit=True)
            except TicketPathOverlap:
                _ = self._connection.execute("DELETE FROM finding_needs WHERE finding_id=? AND path=?", (finding_id, path))
                _ = self._connection.execute("INSERT OR IGNORE INTO blocked_finding_needs VALUES (?,?)", (finding_id, path))
                return
            if path in self.finding_needs(finding_id, acquired_only=True):
                return
            updated = None
            if not isinstance(ticket, NoBuildTicket) and ticket["state"] in ("assigned", "checkpointed"):
                plan = self.open_ticket_reservation(ticket)
                updated = replace(plan, entries=plan.entries | {entry})
            if updated and not isinstance(ticket, NoBuildTicket):
                self._save_reservation(ticket["id"], updated)
            _ = self._connection.execute("DELETE FROM blocked_finding_needs WHERE finding_id=? AND path=?",
                                         (finding_id, path))
            _ = self._connection.execute(
                "INSERT OR IGNORE INTO finding_needs VALUES (?,?,?)", (finding_id, path, _now()),
            )
            if not isinstance(ticket, NoBuildTicket):
                self._check_ticket_pipelines(ticket["unit"])

    def check_blocked_needs(self, ticket: TicketRecord) -> None:
        if self._ticket_writer is not None:
            _ = _decision(self._ticket_writer, "reservation-blocked", ticket["id"], ticket["finding_ids"])
            return
        rows = cast(list[tuple[str]], self._connection.execute(
            "SELECT DISTINCT path FROM blocked_finding_needs WHERE finding_id IN "
            + "(SELECT value FROM json_each(?)) ORDER BY path", (json.dumps(ticket["finding_ids"]),),
        ).fetchall())
        if rows:
            raise LedgerError(f"{ticket['id']}: blocked need: " + ", ".join(path for path, in rows))

    def _acquire_blocked_needs(self, ticket: TicketRecord) -> None:
        ids = json.dumps(ticket["finding_ids"])
        members = "finding_id IN (SELECT value FROM json_each(?))"
        _ = self._connection.execute("INSERT INTO finding_needs SELECT finding_id,path,? FROM blocked_finding_needs WHERE "
                                     + members, (_now(), ids))
        _ = self._connection.execute("DELETE FROM blocked_finding_needs WHERE " + members, (ids,))

    def _rust_ticket_edit(self, ticket: TicketRecord, action: str, now: str, edit: dict[str, object],
                          plan: TicketReservation | None = None) -> None:
        self._apply_rust_ticket(action, {
            "id": ticket["id"], "revision": self.revision(), "recorded_at": now,
            "edit": {"action": action, **edit}, "plan": self._reservation_json(plan) if plan else None,
        })

    def _ticket_read(self, operation: str, *, locked: bool = False, **inputs: object) -> dict[str, object]:
        """Only pass locked immediately after BEGIN IMMEDIATE, before any writes."""
        if self._in_own_transaction() and not locked and operation != "fold_members":
            raise LedgerError(f"{operation}: cannot read a separate snapshot during a transaction")
        action = "yield-findings" if operation == "yield_findings" else "checkpoint"
        try:
            request: dict[str, object] = {"operation": operation, **inputs}
            if (operation in ("recheck_merged", "quiet_follow") or (operation == "rename_proofs" and "applied_only" in inputs)
                    or (operation == "reservation" and (inputs["change"] == "assign" or "checkpoint" in inputs))):
                writer = self._ticket_writer
                with _ticket_session(writer) if writer is not None and not _rule_request.in_setup() else nullcontext():
                    reply = _rule_request.read("ticket_snapshot", repo=str(self.repo), ledger=str(self.database), request=request)
            else:
                command = ("cargo-style", "ticket", action)
                try:
                    if self._ticket_writer is not None and operation in ("build_proof", "fold_members"):
                        binary, requirements = _requirements(self._ticket_writer)
                        request = {"operation": "checked_read", "requirements": requirements, "request": request}
                    else:
                        binary = style_reader.reader_binary(use="ticket")
                    command = (str(binary), "ticket", action)
                    result = subprocess.run([*command, "--repo", self.repo,
                                             "--ledger", self.database], input=json.dumps(request),
                                            text=True, capture_output=True, check=False)
                except (OSError, style_reader.ReaderError) as error:
                    raise _reader_start_failure(command, error) from error
                if result.returncode:
                    # Remove this check when the minimum reader version supports checked reads.
                    if "checked_read" in result.stderr:
                        raise LedgerError(f"{binary} does not support checked ticket reads. Update cargo-style.")
                    raise LedgerError(result.stderr.strip() or f"ticket {action} exited {result.returncode}")
                reply = json_object(cast(object, json.loads(result.stdout)))
            if reply.get("status") == "changed":
                raise ChangedBeforeLock(text(reply["message"]))
            return reply
        except (OSError, style_reader.ReaderError, json.JSONDecodeError) as error:
            raise LedgerError(str(error)) from error

    @_ticket_operation("yield")
    def ticket_yield(self, id: str, path: str) -> tuple[str, ...]:
        """Give up the assigned ticket's work on path, and return the proposal findings that the yield frees.

        The ticket's verdicts and unfiled held findings on path go. A proposal ticket also yields its findings at path:
        each stays filed under its decision with no build ticket, so a later proposal ticket takes it, and this ticket
        no longer lists it. It refuses a path with no finding of the ticket, a path that holds every finding the ticket
        has left, and a yield that a kept finding can need (_yield_couplings). A structure ticket refuses. A recorded
        yield changes nothing. The git reads run before the write lock; if the ticket, its findings or the commit they
        read change before the lock, the yield starts again.
        """
        if self._ticket_writer is None:
            path = self._path(path)

        def recorded(ticket: TicketRecord) -> bool:
            """Whether the ticket already yielded path; refuses a ticket that cannot yield."""
            if ticket["state"] != "assigned":
                raise LedgerError(f"{id}: cannot yield from {ticket['state']}")
            if ticket["kind"] == "structure":
                raise LedgerError(f"{id}: cannot yield a structure ticket")
            return any(yielded["path"] == path for yielded in ticket["yielded"])

        def attempt() -> tuple[str, ...]:
            if self._ticket_writer is not None:
                words = self._reader_word_class.value if self._maintaining_findings else "ascii"
                if self._in_own_transaction():
                    raise LedgerError("yield_path: cannot read a separate snapshot during a transaction")
                plan = self._proof_read("yield_path", id=id, path=path, reservation=words)
                if plan["status"] == "matching":
                    return ()
                with self._write_transaction(immediate=True):
                    if self.revision() != plan["revision"]:
                        raise ChangedBeforeLock(f"{id}: the ticket changed during yield; rerun")
                    ticket = self._ticket(id)
                    previous = self.open_ticket_reservation(ticket)
                    reservation = json_object(plan["reservation"])
                    if "candidate" in plan:
                        change = {"update": {"previous": self._reservation_data(previous), "release": True}}
                        reservation.update(json_object(_decision(self._ticket_writer, "reservation-finish", id,
                                                                 ticket["unit"], change, plan["candidate"])))
                    updated = self._reservation_reply(ticket, self.revision(), reservation)
                    if isinstance(updated, RefusedReservation):
                        raise LedgerError(updated.reason)
                    self._rust_ticket_edit(ticket, "yield-path", _now(), {"path": plan["path"]}, previous)
                    self._save_reservation(id, updated)
                return tuple(map(style_reader.json_text, style_reader.json_list(plan["freed"])))
            ticket = self._ticket(id)
            self._check_publication_mutation(id)
            if recorded(ticket):
                return ()
            findings = tuple(self._held(finding_id) for finding_id in ticket["finding_ids"])
            read = self._yielded_findings(ticket, findings, path)
            freed = read.freed if isinstance(read, FindingYield) else ()
            with self._connection:
                _ = self._connection.execute("BEGIN IMMEDIATE")
                current = self._ticket(id)
                self._check_publication_mutation(id)
                if recorded(current):
                    return ()
                if current != ticket or tuple(self._held(finding_id) for finding_id in current["finding_ids"]) != findings:
                    raise ChangedBeforeLock(f"{id}: the ticket changed while it yielded {path}; rerun")
                if isinstance(read, FindingYield) and (current["base"] or self.synced_commit()) != read.read_commit:
                    raise ChangedBeforeLock(f"{id}: the synced tip moved while it yielded {path}; rerun")
                now = _now()
                _ = self._connection.execute("DELETE FROM judgments WHERE ticket=? AND path=?", (id, path))
                _ = self._connection.execute(
                    "DELETE FROM held_findings WHERE ticket=? AND path=? AND state='unfiled'", (id, path),
                )
                if freed:
                    self._release_yielded_findings(ticket, frozenset(freed), now)
                _ = self._connection.execute("INSERT INTO ticket_yields VALUES (?,?,?)", (id, path, now))
                self._refresh_reservation(self._ticket(id), self.open_ticket_reservation(ticket), release=True)
            return freed

        return self._retry(attempt)

    @_ticket_operation("yield")
    def ticket_yield_findings(self, id: str, identities: Sequence[str]) -> tuple[YieldedFinding, ...]:
        """Release named findings and all findings that share their edit paths."""
        if self._ticket_writer is None and not identities:
            raise LedgerError(f"{id}: name at least one finding to yield")

        def pending(ticket: TicketRecord) -> tuple[str, ...]:
            recorded = {identity for identity, in cast(list[tuple[str]], self._connection.execute(
                "SELECT finding_id FROM ticket_finding_yields WHERE ticket=?", (id,),
            ).fetchall())}
            named = tuple(identity for identity in dict.fromkeys(identities) if identity not in recorded)
            if not named:
                return ()
            if ticket["state"] != "assigned" or ticket["kind"] != "proposal":
                raise LedgerError(f"{id}: yielding findings requires an assigned proposal ticket")
            for identity in named:
                if identity not in ticket["finding_ids"]:
                    raise LedgerError(f"{identity}: finding does not belong to ticket {id}")
            return named

        def attempt() -> tuple[YieldedFinding, ...]:
            if self._ticket_writer is not None:
                with _ticket_session(self._ticket_writer):
                    plan = self._path_read(yield_findings={"ledger": str(self.database), "id": id, "named": identities})
                    if plan["status"] == "matching":
                        return ()
                    if plan["status"] == "changed":
                        raise ChangedBeforeLock(text(plan["message"]))
                    yielded = tuple(YieldedFinding(style_reader.json_text(row["finding_id"]),
                                                   style_reader.json_text(row["reason"]))
                                    for row in map(style_reader.json_object, style_reader.json_list(plan["freed"])))
                    with self._write_transaction(immediate=True):
                        if self.revision() != plan["revision"]:
                            raise ChangedBeforeLock(f"{id}: the ticket changed during yield; rerun")
                        ticket = self._ticket(id)
                        previous = self.open_ticket_reservation(ticket)
                        updated = self._reservation_change(ticket, previous, release=True, locked=True,
                                                           freed=[item.finding_id for item in yielded])
                        self._rust_ticket_edit(ticket, "yield-findings", _now(),
                                               {"named": plan["named"], "paths": plan["paths"]}, previous)
                        self._save_reservation(id, updated)
                    return yielded
            ticket = self._ticket(id)
            self._check_publication_mutation(id)
            named = pending(ticket)
            if not named:
                return ()
            tip = self.synced_commit()
            _ = _git(self.repo, "cat-file", "-e", f"{tip}^{{tree}}")
            findings = tuple(self._held(identity) for identity in ticket["finding_ids"])
            needs = tuple(self.finding_needs(finding.finding_id) for finding in findings)
            yielded = self._finding_yield_closure(ticket["base"], tip, named, findings)
            with self._connection:
                _ = self._connection.execute("BEGIN IMMEDIATE")
                current = self._ticket(id)
                self._check_publication_mutation(id)
                if not pending(current):
                    return ()
                if (current != ticket or self.synced_commit() != tip
                        or tuple(self._held(identity) for identity in current["finding_ids"]) != findings
                        or tuple(self.finding_needs(finding.finding_id) for finding in findings) != needs):
                    raise ChangedBeforeLock(f"{id}: the ticket or its edit paths changed during yield; rerun")
                if len(yielded) == len(findings):
                    raise LedgerError(f"{id}: the yield frees every finding; drop the ticket with style_ledger.py ticket drop")
                now = _now()
                freed = frozenset(item.finding_id for item in yielded)
                self._release_yielded_findings(ticket, freed, now)
                kept = tuple(finding for finding in findings if finding.finding_id not in freed)
                kept_issues = {str(finding.state.proposal) for finding in kept if isinstance(finding.state, Filed)}
                self._keep_yield_decisions(ticket, kept_issues)
                kept_rules = {finding.rule for finding in kept}
                _ = self._connection.execute(
                    "UPDATE tickets SET rules=?,rule_blobs=? WHERE id=?",
                    (json.dumps([rule for rule in ticket["rules"] if rule in kept_rules]),
                     json.dumps({rule: blob for rule, blob in ticket["rule_blobs"].items() if rule in kept_rules}), id),
                )
                _ = self._connection.executemany(
                    "INSERT INTO ticket_finding_yields VALUES (?,?,?,?)",
                    [(id, item.finding_id, item.reason, now) for item in yielded],
                )
                self._refresh_reservation(self._ticket(id), self.open_ticket_reservation(ticket), release=True)
            return yielded

        return self._retry(attempt)

    def _release_yielded_findings(self, ticket: TicketRecord, freed: frozenset[str], now: str) -> None:
        _ = self._connection.executemany(
            "UPDATE held_findings SET build_ticket='',updated_at=? WHERE finding_id=?",
            [(now, identity) for identity in sorted(freed)],
        )
        kept = [identity for identity in ticket["finding_ids"] if identity not in freed]
        _ = self._connection.execute(
            "UPDATE tickets SET finding_ids=?,updated_at=? WHERE id=?", (json.dumps(kept), now, ticket["id"]),
        )

    def _keep_yield_decisions(self, ticket: TicketRecord, kept: set[str]) -> None:
        """Keep the decision links that still have work in the ticket."""
        removed = tuple(str(issue) for issue in self.ticket_proposals(ticket["id"]) if str(issue) not in kept)
        if not removed:
            return
        _ = self._connection.executemany(
            "DELETE FROM ticket_proposals WHERE ticket=? AND proposal=?", [(ticket["id"], issue) for issue in removed],
        )
        if ticket["proposal"] in removed:
            _ = self._connection.execute("UPDATE tickets SET proposal=? WHERE id=?", (min(kept), ticket["id"]))

    def _finding_yield_closure(self, base: str, tip: str, named: tuple[str, ...],
                               findings: tuple[HeldFinding, ...]) -> tuple[YieldedFinding, ...]:
        # Load the planner here because its footprint reader depends on the ledger.
        planner = import_module("scripts.style.style_plan")
        edit_paths = cast(Callable[[Ledger, str, str, tuple[HeldFinding, ...]], dict[str, tuple[str, ...]]],
                          planner.finding_edit_paths)
        paths = edit_paths(self, base, tip, findings)
        by_path: dict[str, list[str]] = defaultdict(list)
        for identity, footprint in paths.items():
            for path in footprint:
                by_path[path].append(identity)
        reasons = dict.fromkeys(named, "named")
        pending = deque(named)
        while pending:
            for path in paths[pending.popleft()]:
                for identity in by_path.pop(path, ()):
                    if identity not in reasons:
                        reasons[identity] = f"coupled through {path}"
                        pending.append(identity)
        return tuple(YieldedFinding(identity, reason) for identity, reason in reasons.items())

    def _private_proof(self) -> bool:
        """Only this connection can read an open transaction or an in-memory preview."""
        return self._in_own_transaction() or (not self._maintain_findings and self._connection.execute(
            "SELECT 1 FROM pragma_database_list WHERE name='main' AND file=''").fetchone() is not None)

    def _proof_read(self, operation: str, **inputs: object) -> dict[str, object]:
        """Send the selected rows in one request when the reader cannot use the committed ledger."""
        writer = self._ticket_writer
        assert writer is not None
        request: dict[str, object] = {"operation": operation, **inputs}
        try:
            if operation == "yield_path" or (self._private_proof() and operation != "build_proof"):
                request = json_object(_decision(writer, "proof-rows", request))
                if operation == "yield_path" and "status" in request:
                    return request
            with _rule_request.session(_requirements(writer)):
                reply = _rule_request.read("ticket_snapshot", repo=str(self.repo), ledger=str(self.database),
                                           request=request)
        except (OSError, sqlite3.Error, style_reader.ReaderError, json.JSONDecodeError) as error:
            raise CheckCouldNotRun(str(error)) from error
        if reply.get("status") == "changed":
            raise ChangedBeforeLock(text(reply["message"]))
        return reply

    @contextmanager
    def _proof_write(self) -> Generator[None]:
        """Keep a caller's transaction open when a proof changes the ledger."""
        if self._lock_before_reads or not self._connection.in_transaction:
            with self._write_transaction(immediate=True):
                yield
            return
        _ = self._connection.execute("SAVEPOINT ticket_proof")
        try:
            yield
        except BaseException:
            _ = self._connection.execute("ROLLBACK TO ticket_proof")
            raise
        finally:
            _ = self._connection.execute("RELEASE ticket_proof")

    def bulk_refusals(self, ticket: str) -> tuple[BulkRefusal, ...]:
        rows = cast(list[tuple[str, str, str, str]], self._connection.execute(
            "SELECT finding_id,ticket,reason,at FROM bulk_refusals WHERE ticket=? ORDER BY finding_id", (ticket,),
        ).fetchall())
        return tuple(BulkRefusal(*row) for row in rows)

    def bulk_share_checkpoint(self, ids: Sequence[str]) -> None:
        """Persist one workspace proof group after every decision ticket reaches the same checkpoint.

        This shares one family's workspace evidence, never approval or finding ownership. A partial checkpoint is recoverable:
        repeat the ordinary checkpoints, then this operation. No proof group exists until all have succeeded.
        """
        writer = self._ticket_writer
        if writer is not None:
            def share() -> None:
                result = json_object(_decision(writer, "proof-share", ids))
                members = tuple(map(text, json_list(result["members"])))
                if not members:
                    return
                with self._proof_write():
                    if result["revision"] != self.revision():
                        raise ChangedBeforeLock("workspace tickets changed before sharing the checkpoint")
                    self._ensure_rust_ticket("share-checkpoint", members)

            self._retry(share)
            self._binding_proofs.clear()
            return
        members = tuple(sorted(set(ids)))
        if not members:
            return
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            tickets = tuple(self._ticket(id) for id in members)
            first = tickets[0]
            signature = (first["base"], first["branch"], first["checkpoint"], first["rules"])
            if (not all(signature[:3]) or len(first["rules"]) != 1 or first["family"] not in {"names", "values"}
                    or any(ticket["kind"] != "proposal" or ticket["family"] != first["family"]
                           or ticket["crate"] != "." or ticket["state"] not in ("checkpointed", "merged")
                           or (ticket["base"], ticket["branch"], ticket["checkpoint"], ticket["rules"]) != signature
                           for ticket in tickets)):
                raise LedgerError("workspace proof requires one rule, base, branch and checkpoint on same-family names or values proposal tickets")
            existing = cast(list[tuple[str, str]], self._connection.execute(
                "SELECT ticket,batch FROM bulk_workspace_tickets WHERE batch IN "
                + "(SELECT batch FROM bulk_workspace_tickets WHERE ticket IN ("
                + ",".join("?" for _ in members) + "))", members,
            ).fetchall())
            if existing and (set(id for id, _ in existing) != set(members)
                             or any(batch != members[0] for _, batch in existing)):
                raise LedgerError("workspace ticket already belongs to another proof group")
            _ = self._connection.executemany(
                "INSERT OR IGNORE INTO bulk_workspace_tickets VALUES (?,?)", [(id, members[0]) for id in members],
            )
        self._binding_proofs.clear()

    def _rust_binding_renames(self, ticket: TicketRecord, paths: Sequence[str],
                              commit: str) -> dict[str, tuple[BindingRename, ...]]:
        result = self._proof_read("binding_renames", id=ticket["id"], paths=paths, commit=commit)
        if result["revision"] != self.revision() or self._ticket(ticket["id"]) != ticket:
            raise ChangedBeforeLock("ticket changed during the binding proof")
        groups = style_reader.json_object(result["renames"])
        return {path: tuple(BindingRename(style_reader.json_integer(row["line"]), style_reader.json_text(row["text"]),
                                          style_reader.json_text(row["old"]), style_reader.json_text(row["new"]))
                            for row in map(style_reader.json_object, style_reader.json_list(groups[path])))
                for path in paths}

    def _binding_renames(self, ticket: TicketRecord, path: str, commit: str) -> tuple[BindingRename, ...]:
        """The ticket's own renames plus recorded companions at this exact checkpoint."""
        if self._ticket_writer is not None:
            return self._rust_binding_renames(ticket, (path,), commit)[path]
        membership = "t.id=?"
        parameters: tuple[str, ...] = (path, ticket["id"])
        if ticket["checkpoint"] == commit:
            membership += (" OR (t.id IN (SELECT ticket FROM bulk_workspace_tickets WHERE batch="
                           + "(SELECT batch FROM bulk_workspace_tickets WHERE ticket=?)) "
                           + "AND t.state IN ('checkpointed','merged') AND t.base=? AND t.branch=? "
                           + "AND t.checkpoint=? AND t.rules=?)")
            parameters += (ticket["id"], ticket["base"], ticket["branch"], commit, json.dumps(ticket["rules"]))
        # Filter by path in SQL: a workspace proof must not load every finding once per edited file.
        rows = cast(list[tuple[str, str, str, int, str]], self._connection.execute(
            "SELECT h.kind,h.before,h.after,h.line,h.text FROM tickets t JOIN json_each(t.finding_ids) f "
            + "JOIN held_findings h ON h.finding_id=f.value WHERE h.path=? AND (" + membership + ") "
            + "ORDER BY t.id,h.finding_id", parameters,
        ).fetchall())
        return tuple(pair for kind, before, after, line, text in rows
                     if isinstance(pair := binding_rename(kind, before, after, line, text), BindingRename))

    def _rust_release(self, id: str, operation: str, **inputs: object) -> tuple[BulkRefusal, ...]:
        policy = Path(approved_renames.__file__).with_name("rename_policy.toml")
        keeps_decisions = operation == "ticket_refuse" or inputs.get("keep_decisions") is True

        def release() -> tuple[BulkRefusal, ...]:
            request = dict(inputs)
            if keeps_decisions:
                proposals = named_proposals(self.ticket_proposals(id))
                if proposals is not ProposalFiles.LIVE:
                    request["proposals"] = proposals
            reply = self._proof_read(operation, id=id, policy=str(policy), **request)
            with self._proof_write():
                if reply["revision"] != self.revision():
                    raise ChangedBeforeLock(f"{id}: the ticket changed before release")
                ticket = self._ticket(id)
                self._check_publication_mutation(id)
                recorded = self.bulk_refusals(id)
                if reply["recorded"] != [dict(finding_id=row.finding_id, ticket=row.ticket, reason=row.reason, at=row.at)
                                         for row in recorded]:
                    raise ChangedBeforeLock(f"{id}: the refusals changed before release")
                if reply["status"] == "matching":
                    return recorded
                edit = style_reader.json_object(reply["edit"])
                rules = edit["decision_rules"]
                if rules is not None:
                    expected = {Path(path): rule for path, rule in style_reader.json_object(rules).items()}
                    decisions = ProposalReader(expected)
                    for issue, rule in expected.items():
                        if decisions.read(issue).value("style_rule") != rule:
                            raise ChangedBeforeLock(f"{id}: the decision changed before release")
                self._rust_ticket_edit(ticket, "refuse", _now(), edit)
            self._binding_proofs = {key: proof for key, proof in self._binding_proofs.items() if key[0] != id}
            return self.bulk_refusals(id)

        return self._retry(release)

    def ticket_refuse(self, id: str, findings: Sequence[str], by: str, reason: str) -> tuple[BulkRefusal, ...]:
        """Release a person's named findings while keeping every contributing decision buildable."""
        if self._ticket_writer is not None:
            return self._rust_release(id, "ticket_refuse", findings=findings, by=by, reason=reason)
        if not by.strip() or not reason.strip():
            raise LedgerError("ticket refuse requires a non-empty --by and --reason")
        if not findings:
            raise LedgerError("ticket refuse requires at least one finding")
        return self.bulk_release(id, dict.fromkeys(findings, reason), keep_decisions=True)

    def bulk_release(self, id: str, reasons: Mapping[str, str | OuterBindingBlocked | OuterBindingUnproved], *, keep_decisions: bool = False) -> tuple[BulkRefusal, ...]:
        """Record refusals and release only those findings, atomically; repeated refusals change nothing.

        Each finding keeps its filed or waived state. Removing ticket membership prevents merge-time checks from
        counting it as part of this batch, and clearing build_ticket makes filed findings available to an ordinary
        ticket. A person's refusal must leave a filed finding of each decision's rule in the ticket.
        """
        supplied = {identity: cause for identity, cause in reasons.items()
                    if isinstance(cause, OuterBindingBlocked | OuterBindingUnproved)}
        messages = {identity: cause.reason if isinstance(cause, OuterBindingBlocked | OuterBindingUnproved) else cause
                    for identity, cause in reasons.items()}
        if self._ticket_writer is not None:
            return self._rust_release(id, "bulk_release", keep_decisions=keep_decisions, entries=[
                {"identity": identity, "reason": reason,
                 "disposition": self._rust_disposition(supplied[identity]) if identity in supplied else None}
                for identity, reason in messages.items()
            ])
        if any(not reason.strip() for reason in messages.values()):
            raise LedgerError("bulk refusal requires a reason")
        # Reuse the syntax proof for released renames; a scope block has a structured disposition too.
        blocks: dict[str, OuterBindingBlocked | OuterBindingUnproved] = dict(supplied)
        for identity in messages:
            if identity in blocks:
                continue
            finding = self._held(identity)
            if not isinstance(approved_renames.refactor_rename(finding.kind, finding.before, finding.after,
                                             finding.line, finding.text), BindingRename):
                continue
            head = _git(self.repo, "rev-parse", "HEAD")
            if self._use_finding_reader():
                check = self._held_built_check(finding, head).admission
            else:
                source = self._file_at(head, finding.path)
                check = self.local_rename_admission(finding, finding.path, source.decode(errors="replace")
                                                    if isinstance(source, bytes) else approved_renames.CurrentRenameSourceUnavailable())
            if isinstance(check, OuterBindingBlocked | OuterBindingUnproved):
                blocks[identity] = check
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            ticket = self._ticket(id)
            if ticket["kind"] != "proposal" or ticket["state"] not in ("assigned", "checkpointed"):
                raise LedgerError(f"{id}: refusal requires an assigned or checkpointed proposal ticket")
            self._check_publication_mutation(id)
            recorded = self.bulk_refusals(id)
            known = {row.finding_id for row in recorded}
            pending = {identity: reason for identity, reason in messages.items() if identity not in known}
            if not pending:
                return recorded
            for identity in pending:
                finding = self._held(identity)
                if (identity not in ticket["finding_ids"] or finding.build_ticket != BuildTicket(id)
                        or not isinstance(finding.state, Filed | Waived)):
                    raise LedgerError(f"{identity}: finding does not belong to ticket {id}")
            if keep_decisions:
                remaining = self.named_held(tuple(identity for identity in ticket["finding_ids"] if identity not in pending))
                issues = self.ticket_proposals(id)
                decisions = ProposalReader(issues)
                for issue in issues:
                    rule = decisions.read(issue).value("style_rule")
                    if not any(isinstance(finding.state, Filed) and finding.state.proposal == issue
                               and base_rule(finding.rule) == rule for finding in remaining):
                        raise LedgerError(f"{id}: refusal leaves issue {issue} without a finding of its rule {rule}")
            now = _now()
            for identity, reason in pending.items():
                if identity in blocks:
                    self._record_rename_block(identity, blocks[identity])
                _ = self._connection.execute("INSERT INTO bulk_refusals VALUES (?,?,?,?)", (identity, id, reason, now))
                _ = self._connection.execute(
                    "UPDATE held_findings SET build_ticket='',updated_at=? WHERE finding_id=?", (now, identity),
                )
            _ = self._connection.execute("UPDATE tickets SET finding_ids=?,updated_at=? WHERE id=?",
                                         (json.dumps([identity for identity in ticket["finding_ids"] if identity not in pending]), now, id))
        self._binding_proofs = {key: proof for key, proof in self._binding_proofs.items() if key[0] != id}
        return self.bulk_refusals(id)

    def _yielded_findings(self, ticket: TicketRecord, findings: tuple[HeldFinding, ...],
                          path: str) -> FileYield | FindingYield:
        """What a yield of path frees; refuses a path the ticket cannot yield.

        A proposal ticket frees its findings at path, read at its base, or at the synced tip while it has none. Any
        other ticket yields a file of its own and frees no finding.
        """
        if ticket["kind"] != "proposal":
            if path not in ticket["files"]:
                raise LedgerError(f"{ticket['id']}: {path} is not in ticket files")
            return FileYield()
        freed = tuple(finding for finding in findings if finding.path == path)
        kept = tuple(finding for finding in findings if finding.path != path)
        if not freed:
            raise LedgerError(f"{ticket['id']}: no finding of the ticket is at {path}")
        if not kept:
            raise LedgerError(f"{ticket['id']}: {path} holds every finding the ticket has left; "
                              + "drop the ticket with style_ledger.py ticket drop")
        commit = ticket["base"] or self.synced_commit()
        couplings = self._yield_couplings(commit, freed, kept)
        if couplings:
            raise LedgerError(f"{ticket['id']}: a kept finding can need a finding at {path}, so the ticket cannot "
                              + "yield it; drop the ticket instead: " + " | ".join(couplings))
        return FindingYield(tuple(finding.finding_id for finding in freed), commit)

    def _yield_couplings(self, commit: str, freed: tuple[HeldFinding, ...], kept: tuple[HeldFinding, ...]) -> tuple[str, ...]:
        """Why a kept finding can need a freed one to build, read at commit; none when it cannot.

        A kept finding in a crate with no freed finding cannot. In a crate that holds both, each finding of the crate
        must be a plain file rename (`file_rename`), and: no freed file names a kept module, by its old or new name;
        no freed rename and kept rename share a new name, and neither takes the other's old name; and no file of the
        crate, or file that the crate mounts from outside its folder, reaches a renamed module by a path that holds
        none of its names (_hidden_module_paths).
        """
        tip = self._tip(commit)
        shared = frozenset(tip.crate(finding.path) for finding in freed) & frozenset(tip.crate(finding.path) for finding in kept)
        reasons, mounted = self._crossing_mounts(tip, frozenset(finding.path for finding in (*freed, *kept)), shared)
        for crate in sorted(shared):
            yielded = tuple(finding for finding in freed if tip.crate(finding.path) == crate)
            still = tuple(finding for finding in kept if tip.crate(finding.path) == crate)
            reasons += self._crate_couplings(commit, crate, yielded, still, tuple(dict.fromkeys(mounted.get(crate, ()))))
        return tuple(dict.fromkeys(reasons))

    def _crossing_mounts(self, tip: RepositoryTip, paths: frozenset[str],
                         shared: frozenset[str]) -> tuple[list[str], dict[str, list[str]]]:
        """Why a `path` attribute in any Rust file of the repository can join a finding at paths to another crate, and
        the Rust files that each crate of shared mounts from outside its folder.

        A reading outside the declaring crate's folder compiles a file of one crate into another. It refuses only when
        a finding is in the declaring file, the mounted file or a file under the mounted folder. A crate of shared
        (one that holds a freed and a kept finding) scans each file it mounts with its own files, so a mount refuses
        there only when it leaves the repository, where no scan reads. An unread attribute, and one that mounts a file
        not named `.rs`, refuse wherever they are. One `git cat-file --batch` reads every file.
        """
        reasons: list[str] = []
        mounted: dict[str, list[str]] = {}
        blobs = {path: blob for path, blob in tip.blobs.items() if path.endswith(".rs")}
        for path, content in blob_contents(self.repo, blobs):
            for attribute in _path_attributes(path, content):
                if isinstance(attribute, UnreadPathAttribute):
                    reasons.append(f"{path} {attribute.reason}")
                    continue
                home = tip.crate(path)
                # Only `.rs` files are read here, so a mounted file of another name could mount further files unseen.
                if isinstance(attribute, MountedFile):
                    reasons += [f"{path} mounts {reading}, which is not a .rs file" for reading in attribute.readings
                                if not reading.endswith(".rs")]
                kind = "file" if isinstance(attribute, MountedFile) else "folder"
                for reading in attribute.readings:
                    if not reading.startswith("..") and tip.crate(reading) == home:
                        continue
                    reason = f"{path} mounts {reading}, a {kind} outside {home}"
                    if path in paths or any(found == reading or found.startswith(reading + "/") for found in paths):
                        reasons.append(reason)
                    elif home in shared and reading.startswith(".."):
                        reasons.append(reason)
                    elif home in shared:
                        mounted.setdefault(home, []).extend(
                            file for file in tip.rust_files if file == reading or file.startswith(reading + "/"))
        return reasons, mounted

    def _crate_couplings(self, commit: str, crate: str, freed: tuple[HeldFinding, ...],
                         kept: tuple[HeldFinding, ...], mounted: tuple[str, ...]) -> list[str]:
        moves = {finding.finding_id: file_rename(finding.kind, finding.path, finding.after) for finding in (*freed, *kept)}
        renames = {finding_id: moved for finding_id, moved in moves.items() if isinstance(moved, FileRename)}
        if len(renames) < len(moves):
            return [f"{finding_id} is not a file rename, and {crate} holds a freed and a kept finding"
                    for finding_id in moves if finding_id not in renames]
        reasons: list[str] = []
        for finding in freed:
            yielded = renames[finding.finding_id]
            words = _code_words(self._commit_file(commit, finding.path))
            for other in kept:
                moved = renames[other.finding_id]
                names = {moved.old_stem, moved.new_stem}
                if isinstance(words, UnreadableCode):
                    reasons.append(f"{finding.path} does not tokenize")
                else:
                    reasons += [f"{finding.path} names {name}, a module that {other.finding_id} renames"
                                for name in sorted(names & set(words))]
                shared = ({yielded.new_stem} & names) | ({moved.new_stem} & {yielded.old_stem})
                reasons += [f"{finding.finding_id} and {other.finding_id} both rename to or from {name}" for name in sorted(shared)]
        return reasons + self._hidden_module_paths(commit, crate, tuple(renames.values()), mounted)

    def _hidden_module_paths(self, commit: str, crate: str, renames: tuple[FileRename, ...],
                             mounted: tuple[str, ...]) -> list[str]:
        """Why a file of the crate, or a file in mounted that the crate mounts from outside its folder, can reach a
        renamed module by a path that holds none of its names.

        A public use of a module name re-exports it, a glob use of a renamed module's parent imports its name, and an
        `include`, `macro_rules` or `macro` word can build a path that no scan reads. Modules come from the folder
        layout under `src` (style_footprint.crate_module), and each file of the crate must tokenize.
        """
        root = PurePosixPath(crate) / "src"
        reasons: list[str] = []
        parents: set[tuple[str, ...]] = set()
        for moved in renames:
            module = style_footprint.crate_module(moved.old, root)
            if isinstance(module, style_footprint.OutsideCrate):
                reasons.append(f"{moved.old} is not a module file of {crate}")
            else:
                parents.add(module[:-1])
        names = {name for moved in renames for name in (moved.old_stem, moved.new_stem)}
        tip = self._tip(commit)
        for path in (*(path for path in tip.rust_files if tip.crate(path) == crate), *mounted):
            words = _code_words(self._commit_file(commit, path))
            if isinstance(words, UnreadableCode):
                reasons.append(f"{path} does not tokenize")
                continue
            reasons += [f"{path} holds {word}" for word in sorted(style_footprint.UNREAD_CODE_WORDS & set(words))]
            uses = style_footprint.use_items(words)
            reasons += [f"{path} re-exports {name}" for use in uses if "pub" in words[use.start:use.end]
                        for name in sorted(names & set(words[use.start:use.end]))]
            trees = style_footprint.use_trees(words, style_footprint.code_item_starts(words))
            if any(words[index] == "*" and index not in trees.prefixes for use in uses for index in range(use.start, use.end)):
                reasons.append(f"{path} holds a glob use that the scan cannot read")
            globs = [index for index in trees.prefixes if words[index] == "*"]
            if not globs:
                continue
            if path in mounted:
                # The scan does not read the module that the crate mounts the file as, so no glob of the file resolves.
                reasons.append(f"{path} holds a glob use that the scan cannot resolve")
                continue
            home = style_footprint.crate_module(path, root)
            scopes = style_footprint.import_context(words).scopes
            for index in globs:
                sources = _glob_sources(trees.prefixes[index], home, tuple(name.split("@")[0] for name in scopes[index].module))
                if isinstance(sources, style_footprint.UnresolvedPath):
                    reasons.append(f"{path} holds a glob use that the scan cannot resolve")
                else:
                    reasons += [f"{path} glob-imports {'::'.join(('crate', *source))}" for source in sources if source in parents]
        return reasons

    @_ticket_operation("widen")
    def ticket_widen(self, id: str, paths: tuple[str, ...], reason: str, by: str,
                     approved: Callable[[], frozenset[str]]) -> tuple[WidenedPath, ...]:
        """Add paths outside the findings to an open proposal ticket, and return the ticket's widened paths.

        approved reads the decision and returns the paths that its findings and approved renames already allow; it
        raises when the decision is not approved. A path widened again with the same reason changes nothing.
        """
        reason, by = reason.strip(), by.strip()
        if self._ticket_writer is not None:
            normalized = tuple(cast(list[str], _decision(self._ticket_writer, "reservation-authorize",
                                                         id, paths, reason, by)))
            with self._connection:
                _ = self._connection.execute("BEGIN IMMEDIATE")
                return self._rust_widen(self._ticket_writer, id, normalized, reason, by, approved)
        if not reason:
            raise LedgerError(f"{id}: widen requires a reason")
        if not by:
            raise LedgerError(f"{id}: widen requires --by")
        normalized = tuple(dict.fromkeys(self._path(path) for path in paths))
        root = self.repo.resolve()
        for path in normalized:
            if any(mark in path for mark in ("\n", "\r")) or not (root / path).resolve().is_relative_to(root):
                raise LedgerError(f"{id}: invalid authorized path: {path!r}")
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            ticket = self._ticket(id)
            self._check_publication_mutation(id)
            if ticket["kind"] != "proposal":
                raise LedgerError(f"{id}: only a proposal ticket widens; this is a {ticket['kind']} ticket")
            if ticket["state"] in FINAL_TICKET_STATES:
                raise LedgerError(f"{id}: cannot widen a {ticket['state']} ticket")
            previous = {widened["path"]: widened["reason"] for widened in ticket["widened"]}
            for path in normalized:
                if path in previous and previous[path] != reason:
                    raise LedgerError(f"{id}: {path} is already widened for another reason: {previous[path]}")
            added = tuple(path for path in normalized if path not in previous)
            allowed = approved() if added else frozenset[str]()
            for path in added:
                if path in allowed:
                    raise LedgerError(f"{id}: {path} is already allowed by the approved findings")
            if not added:
                return ticket["widened"]
            self._check_widen_overlap(id, frozenset(added))
            now = _now()
            plan = None
            if ticket["state"] in ("assigned", "checkpointed"):
                previous_plan = self.open_ticket_reservation(ticket)
                extra = frozenset(ReservedPath(path, ReservationRole.WIDENED) for path in added)
                plan = replace(previous_plan, entries=previous_plan.entries | self._widened_entries(ticket) | extra)
            _ = self._connection.executemany(
                "INSERT INTO ticket_widened_paths VALUES (?,?,?,?,?)",
                [(id, path, reason, by, now) for path in added],
            )
            if plan is not None:
                self._save_reservation(id, plan)
            self._check_ticket_pipelines(ticket["unit"])
            return self._ticket(id)["widened"]

    def _rust_widen(self, writer: style_reader.TicketWriter, identity: str, paths: tuple[str, ...], reason: str,
                    by: str, approved: Callable[[], frozenset[str]]) -> tuple[WidenedPath, ...]:
        root = self.repo.resolve()
        resolved = [(path, str((root / path).resolve()), repr(path)) for path in paths]
        revision, unit, rows, added = cast(
            tuple[int, str, list[tuple[str, str, str, str]], list[str]],
            _decision(writer, "reservation-widen", identity, resolved, reason, str(root)))
        current = [WidenedPath(path=path, reason=why, widened_by=actor, widened_at=at) for path, why, actor, at in rows]
        if not added:
            return tuple(current)
        allowed = approved()
        overlap = _decision(writer, "reservation-approved", identity, added, sorted(allowed))
        if overlap == "queued":
            request = {"operation": "widen_overlap", "id": identity, "paths": added}
            try:
                with _rule_request.session(_requirements(writer)):
                    reply = _rule_request.read("ticket_snapshot", repo=str(self.repo), ledger=str(self.database), request=request)
            except (OSError, style_reader.ReaderError) as error:
                raise LedgerError(str(error)) from error
            if reply["revision"] != {"revision": revision}:
                raise ChangedBeforeLock(f"{identity}: reservation changed during widening")
            overlap = reply["overlap"]
        if overlap is not None:
            holder, common = cast(tuple[str, list[str]], overlap)
            raise TicketPathOverlap(frozenset(common), holder)
        plan = cast(dict[str, object] | None, _decision(writer, "reservation-widened-plan", identity, added))
        now = _now()
        self._apply_rust_ticket("widen", {
            "id": identity, "revision": revision, "recorded_at": now,
            "edit": {"action": "widen", "paths": added, "reason": reason, "by": by,
                     "approved": True, "allowed": sorted(allowed)},
            "plan": self._reservation_json(self._decode_reservation(plan)) if plan is not None else None,
        })
        self._check_ticket_pipelines(unit)
        current.extend(WidenedPath(path=path, reason=reason, widened_by=by, widened_at=now) for path in added)
        return tuple(sorted(current, key=lambda entry: entry["path"]))

    def _check_widen_overlap(self, id: str, paths: frozenset[str]) -> None:
        """Refuse a path that another queued, assigned or checkpointed ticket holds."""
        added = TicketReservation(frozenset(ReservedPath(path, ReservationRole.WIDENED) for path in paths))
        self._check_reservation_overlap(self._ticket(id), added, include_queued=True)

    def _check_reservation_overlap(self, ticket: TicketRecord | NoBuildTicket, plan: TicketReservation, *,
                                   include_queued: bool = False, include_same_unit: bool = False) -> None:
        if self._ticket_writer is not None and not include_queued:
            identity, unit = ("", "") if isinstance(ticket, NoBuildTicket) else (ticket["id"], ticket["unit"])
            overlap_row = cast(tuple[str, list[str]] | None, _decision(
                self._ticket_writer, "reservation-overlap", identity, unit, include_same_unit or not identity,
                list(plan.paths), list(plan.crate_roots)))
            if overlap_row is not None:
                raise TicketPathOverlap(frozenset(overlap_row[1]), overlap_row[0])
            return
        for other in self.open_tickets(include_queued=include_queued):
            if not isinstance(ticket, NoBuildTicket) and (other["id"] == ticket["id"]
                    or (not (include_queued or include_same_unit) and other["unit"] == ticket["unit"])):
                continue
            held = self.open_ticket_reservation(other)
            if other["state"] == "queued":
                held = replace(held, entries=frozenset(entry for entry in held.entries if entry.role != ReservationRole.NEED))
            overlap = plan.overlap(held)
            if overlap:
                raise TicketPathOverlap(overlap, other["id"])

    def _reservation_commits(self, ticket: TicketRecord, base: str) -> frozenset[str]:
        if self._ticket_writer is not None:
            return frozenset(cast(list[str], _decision(self._ticket_writer, "reservation-commits", base, ticket["checkpoint"])))
        row = cast(tuple[str] | None, self._connection.execute("SELECT tip FROM sync WHERE id=1").fetchone())
        return frozenset(filter(None, (base, ticket["checkpoint"], row[0] if row else "")))

    def _reservation_base(self, ticket: TicketRecord, branch: str = "") -> str:
        if self._ticket_writer is not None:
            plan = json_object(_decision(self._ticket_writer, "reservation-base",
                                          ticket["base"], branch, ticket["branch"]))
            if "commit" in plan:
                return text(plan["commit"])
            for candidate in json_list(plan["candidates"]):
                result = _git_bytes(self.repo, "rev-parse", "--verify", "--quiet", f"{text(candidate)}^{{commit}}",
                                    answers=GitExitAnswers(frozenset({0, 1})))
                if result.returncode == 0:
                    return result.stdout.decode().strip()
            return _git(self.repo, "rev-parse", "--verify", f"{text(plan['required'])}^{{commit}}")
        if ticket["base"]:
            return ticket["base"]
        branch = branch or ticket["branch"]
        if branch:
            result = _git_bytes(self.repo, "rev-parse", "--verify", "--quiet", f"{branch}^{{commit}}",
                                answers=GitExitAnswers(frozenset({0, 1})))
            if result.returncode == 0:
                return result.stdout.decode().strip()
        return _git(self.repo, "rev-parse", "--verify", "HEAD^{commit}")

    def _read_reservation(self, ticket: TicketRecord, change: object, *, locked: bool = False,
                          **inputs: object) -> TicketReservation | RefusedReservation:
        return self._retry(lambda: self._reservation_snapshot(ticket, change, locked, inputs))

    def _reservation_snapshot(self, ticket: TicketRecord, change: object, locked: bool,
                              inputs: Mapping[str, object]) -> TicketReservation | RefusedReservation:
        revision = self.selection_revision()
        writer = self._ticket_writer
        if writer is not None and revision is not None:
            request = {"id": ticket["id"], "change": change, "report": True, **inputs}
            reply = json_object(_decision(writer, "reservation-plan", request))
            if "search" in reply:
                words = self._reader_word_class.value if self._maintaining_findings else "ascii"
                result = self._path_read(proposal={"input": reply["search"], "word_class": words})
                if "plan" in result:
                    result = json_object(_decision(writer, "reservation-finish", ticket["id"], ticket["unit"],
                                                   change, result["plan"]))
                reply.update(result)
        else:
            reply = self._ticket_read("reservation", id=ticket["id"], change=change, report=True, locked=locked,
                                      word_class=self._reader_word_class.value if self._maintaining_findings else "ascii",
                                      **inputs)
        return self._reservation_reply(ticket, revision, reply)

    def _reservation_reply(self, ticket: TicketRecord, revision: int | None,
                           reply: dict[str, object]) -> TicketReservation | RefusedReservation:
        expected = "absent" if revision is None else {"revision": revision}
        if (reply["revision"] != expected or self.selection_revision() != revision
                or self._ticket(ticket["id"]) != ticket):
            raise ChangedBeforeLock(f"{ticket['id']}: ticket changed during reservation planning; rerun")
        if "overlap" in reply:
            raise TicketPathOverlap(frozenset(cast(list[str], reply["overlap"])), style_reader.json_text(reply["holder"]))
        if "refused" in reply:
            return RefusedReservation(style_reader.json_text(reply["refused"]))
        return self._decode_reservation(json_object(reply["plan"]))

    def _reservation_change(self, ticket: TicketRecord, previous: TicketReservation, *, release: bool = False,
                            locked: bool = False, **inputs: object) -> TicketReservation:
        change = {"update": {"previous": self._reservation_data(previous), "release": release}}
        result = self._read_reservation(ticket, change, locked=locked, **inputs)
        if isinstance(result, RefusedReservation):
            raise LedgerError(result.reason)
        return result

    def check_assignment_paths(self, ticket: TicketRecord, branch: str = "") -> TicketReservation:
        """Build the candidate plan and compare all its paths with active reservations."""
        base = self._reservation_base(ticket, branch)
        if self._ticket_writer is not None:
            result = self._read_reservation(ticket, "assign", branch_tip=base)
            if isinstance(result, RefusedReservation):
                raise TicketReservationRefused(result.reason)
            return result
        plan = self._plan_assignment(ticket, base)
        self._check_reservation_overlap(ticket, plan)
        needs = frozenset(entry for entry in plan.entries if entry.role == ReservationRole.NEED)
        if needs:
            self._check_reservation_overlap(ticket, TicketReservation(needs), include_same_unit=True)
        return plan

    def _plan_assignment(self, ticket: TicketRecord, base: str) -> TicketReservation:
        plan = self.reservation_plan(ticket, base, self._reservation_commits(ticket, base))
        if isinstance(plan, RefusedReservation):
            raise TicketReservationRefused(plan.reason)
        return plan

    @staticmethod
    def _reservation_data(plan: TicketReservation) -> dict[str, object]:
        return {
            "base": plan.base,
            "paths": sorted((entry.path, entry.role) for entry in plan.entries),
            "moves": [(move.old, move.new) for move in plan.moves],
            "names": sorted(plan.reference_names),
            "attributes": plan.scan_path_attributes,
            "roots": sorted(plan.crate_roots),
        }

    @staticmethod
    def _reservation_json(plan: TicketReservation) -> str:
        return json.dumps(Ledger._reservation_data(plan))

    def _save_reservation(self, ticket: str, plan: TicketReservation) -> None:
        data = self._reservation_json(plan)
        if self._ticket_source is style_config.ReaderSource.RUST:
            self._apply_rust_ticket("reservation", {"id": ticket, "plan": data})
            return
        _ = self._connection.execute(
            "INSERT INTO ticket_reservations VALUES (?,?) ON CONFLICT(ticket) DO UPDATE SET plan=excluded.plan",
            (ticket, data),
        )

    def _store_reservation_update(self, ticket: TicketRecord, previous: TicketReservation,
                                  updated: TicketReservation) -> None:
        self._check_reservation_update(ticket, previous, updated)
        self._save_reservation(ticket["id"], updated)

    def _check_reservation_update(self, ticket: TicketRecord, previous: TicketReservation,
                                  updated: TicketReservation) -> None:
        if self._ticket_writer is not None:
            change = {"update": {"previous": self._reservation_data(previous), "release": True}}
            reply = json_object(_decision(self._ticket_writer, "reservation-finish", ticket["id"], ticket["unit"],
                                          change, self._reservation_data(updated)))
            if "overlap" in reply:
                raise TicketPathOverlap(frozenset(cast(list[str], reply["overlap"])), style_reader.json_text(reply["holder"]))
            return
        added = frozenset(entry for entry in updated.entries if not previous.blocks(entry.path))
        if added:
            self._check_reservation_overlap(ticket, TicketReservation(added))

    def _refresh_reservation(self, ticket: TicketRecord, previous: TicketReservation, *,
                             release: bool = False, actual: frozenset[str] = _NO_CHECKPOINT_EDITS) -> None:
        updated = self._updated_reservation(ticket, previous, release=release, actual=actual)
        if self._ticket_writer is not None:
            self._save_reservation(ticket["id"], updated)
        else:
            self._store_reservation_update(ticket, previous, updated)

    def _updated_reservation(self, ticket: TicketRecord, previous: TicketReservation, *,
                             release: bool = False, actual: frozenset[str] = _NO_CHECKPOINT_EDITS) -> TicketReservation:
        if self._ticket_writer is not None:
            return self._reservation_change(self._ticket(ticket["id"]), previous, release=release,
                                            checkpoint=ticket["checkpoint"], actual=sorted(actual))
        base = ticket["base"] or previous.base
        commits = self._reservation_commits(ticket, base)
        plan = self.reservation_plan(ticket, base, commits, extra_paths=actual)
        if isinstance(plan, RefusedReservation):
            raise LedgerError(plan.reason)
        if not release:
            retained = frozenset(entry for entry in previous.entries
                                 if entry.role in (ReservationRole.REFERENCE_UPDATE, ReservationRole.CHECKPOINT_EDIT))
            plan = replace(plan, entries=plan.entries | retained)
        return plan

    def open_ticket_reservation(self, ticket: TicketRecord, *, base: str = "") -> TicketReservation:
        """Plan queued work and require a saved plan for work that reached assignment."""
        if self._ticket_writer is not None:
            reply = json_object(_decision(self._ticket_writer, "reservation-open", ticket["id"], ticket["state"], base, []))
            if "resolve" in reply:
                return self._plan_assignment(ticket, self._reservation_base(ticket))
            if "queued" in reply:
                return self._plan_assignment(ticket, text(reply["queued"]))
            return self._decode_reservation(json_object(reply["plan"]))
        if ticket["state"] == "queued":
            return self._plan_assignment(ticket, base or self._reservation_base(ticket))
        row = cast(tuple[str] | None, self._connection.execute(
            "SELECT plan FROM ticket_reservations WHERE ticket=?", (ticket["id"],),
        ).fetchone())
        if not row:
            raise LedgerError(f"{ticket['id']}: missing saved reservation")
        return self._decode_reservation(row[0])

    @staticmethod
    def _decode_reservation(data: str | dict[str, object]) -> TicketReservation:
        encoded = cast(dict[str, object], json.loads(data)) if isinstance(data, str) else data
        return TicketReservation(
            frozenset(ReservedPath(path, ReservationRole(role))
                      for path, role in cast(list[tuple[str, str]], encoded["paths"])),
            cast(str, encoded["base"]),
            tuple(FileRename(old, new) for old, new in cast(list[tuple[str, str]], encoded["moves"])),
            frozenset(cast(list[str], encoded["names"])),
            cast(bool, encoded["attributes"]),
            frozenset(cast(list[str], encoded["roots"])),
            frozenset(cast(list[str], encoded["editable"])) if "editable" in encoded else None,
        )

    def held_findings_for_reservation(self, ticket: TicketRecord) -> tuple[HeldFinding, ...]:
        if self._ticket_writer is not None:
            rows = cast(list[HeldFindingRow], _decision(self._ticket_writer, "reservation-findings", ticket["finding_ids"]))
            return tuple(self._held_from(row) for row in rows)
        findings: list[HeldFinding] = []
        for identity in ticket["finding_ids"]:
            try:
                findings.append(self._held(identity))
            except LedgerError:
                continue
        return tuple(findings)

    @staticmethod
    def _widened_entries(ticket: TicketRecord) -> frozenset[ReservedPath]:
        return frozenset(ReservedPath(entry["path"], ReservationRole.WIDENED) for entry in ticket["widened"])

    def _pipeline_history(self, **inputs: object) -> object:
        command = ("cargo-style", "ticket-work")
        try:
            if _rule_request.in_setup():
                reply = _rule_request.read("pipeline", repo=str(self.repo), **inputs)
            else:
                command = (str(style_reader.reader_binary(use="ticket")), "ticket-work")
                request = {"operation": "pipeline", "repo": str(self.repo), **inputs}
                result = subprocess.run(command, input=json.dumps(request), text=True, capture_output=True, check=False)
                if result.returncode:
                    raise GitReadFailed(command, result.returncode, result.stderr.strip())
                reply = {"result": cast(object, json.loads(result.stdout))}
        except (OSError, style_reader.ReaderError) as error:
            raise _reader_start_failure(command, error) from error
        if "refusal" in reply:
            raise GitReadFailed(command, 2, text(reply["refusal"]))
        answer = reply["result"]
        if isinstance(answer, dict):
            failure = cast(dict[str, object], answer)
            raise GitReadFailed(("git", "-C", str(self.repo), *cast(list[str], failure["git"])),
                                cast(int, failure["status"]), text(failure["stderr"]))
        return answer

    def _pipeline_snapshot(self, pair: dict[str, object]) -> None:
        """Capture local work only for a branch that the unit has checked out."""
        if "git" in pair:
            raise GitReadFailed(("git", "-C", str(self.repo), *cast(list[str], pair["git"])),
                                cast(int, pair["status"]), str(pair["stderr"]))
        if "failure" in pair:
            raise LedgerError(str(pair["failure"]))
        for work in cast(list[dict[str, object]], pair["tickets"]):
            selected = work.get("tree")
            if selected is None:
                continue
            if isinstance(selected, dict):
                result = cast(dict[str, object], selected)
                failure = json_object(result["failure"])
                raise GitReadFailed(("git", "-C", text(result["repo"]), *cast(list[str], failure["git"])),
                                    number(failure["status"]), text(failure["stderr"]))
            plan = self._decode_reservation(json_object(work["plan"]))
            paths = self._reserve_references(plan, frozenset(cast(list[str], pair["commits"]))).paths
            work["end"] = style_footprint.worktree_commit(Path(text(selected)), style_footprint.TicketSourcePaths(tuple(sorted(paths))))

    def _check_ticket_pipelines(self, unit: str = "", *, resume: str = "") -> None:
        """Check each peer pair with an open ticket under the caller's write lock."""
        if self._ticket_writer is not None:
            rows = cast(list[dict[str, object]], _decision(self._ticket_writer, "pipeline-pairs", str(self.repo), unit, resume))
            from scripts.agents import remote

            worktrees = [work for pair in rows for work in cast(list[dict[str, object]], pair.get("tickets", []))
                         if work.get("snapshot") is not None]
            if worktrees:
                branches = [cast(tuple[str, str], work["snapshot"]) for work in worktrees]
                locations: dict[str, tuple[str, str]] = {}
                for name in dict.fromkeys(name for name, _ in branches):
                    location = self.unit_row(name).worktree
                    if isinstance(location, staff.PresentWorktree):
                        locations[name] = (str(location.machine), str(location.path))
                trees = json_list(_decision(self._ticket_writer, "pipeline-snapshots", str(self.repo),
                                            str(remote.local_machine()), locations, branches))
                for work, tree in zip(worktrees, trees, strict=True):
                    work["tree"] = tree
            batch: list[dict[str, object]] = []

            def check_prepared() -> None:
                if not batch:
                    return
                failure = cast(list[object], self._pipeline_history(pairs=batch))
                if failure:
                    pair = batch[cast(int, failure[0])]
                    raise LedgerError(f"{pair['right']}: waiting for merge: {pair['left']}; footprint check: {failure[1]}")

            for pair in rows:
                try:
                    self._pipeline_snapshot(pair)
                except GitReadFailed:
                    check_prepared()
                    raise
                except (OSError, ValueError, subprocess.CalledProcessError) as error:
                    check_prepared()
                    raise LedgerError(f"{pair['right']}: waiting for merge: {pair['left']}; footprint check: {error}") from error
                batch.append(pair)
            check_prepared()
            return
        pairs = cast(list[tuple[str, str]], self._connection.execute(
            "SELECT p.predecessor,p.ticket FROM ticket_predecessors p "
            + "JOIN tickets t ON t.id=p.ticket JOIN tickets peer ON peer.id=p.predecessor "
            + "WHERE t.state<>'dropped' AND peer.state<>'dropped' "
            + "AND (t.state IN ('assigned','checkpointed') OR peer.state IN ('assigned','checkpointed')) "
            + "AND (?='' OR t.unit=?)", (unit, unit),
        ).fetchall())
        for predecessor, successor in pairs:
            self._check_ticket_pair(self._ticket(predecessor), self._ticket(successor))

    @_ticket_operation("resume check")
    def check_ticket_pipeline(self, id: str) -> None:
        """Revalidate a resumed ticket before publishing work; footprint writes cannot race this reading."""
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            if self._ticket_writer is not None:
                self._check_ticket_pipelines(resume=id)
                return
            ticket = self._ticket(id)
            if ticket["state"] in FINAL_TICKET_STATES:
                raise LedgerError(f"{id}: cannot resume or gate from {ticket['state']}")
            if ticket["state"] != "queued":
                _ = self.open_ticket_reservation(ticket)
            self._check_ticket_pipelines(ticket["unit"])

    def reservation_plan(self, ticket: TicketRecord, base: str, commits: frozenset[str], *,
                         extra_paths: frozenset[str] = _NO_CHECKPOINT_EDITS) -> TicketReservation | RefusedReservation:
        """Classify edit paths and collect references at the requested trees."""
        if self._ticket_writer is not None:
            return self._read_reservation(ticket, "plan", trees=(base, sorted(commits)), actual=sorted(extra_paths))
        entries = set(self._widened_entries(ticket))
        entries.update(ReservedPath(path, ReservationRole.CHECKPOINT_EDIT) for path in extra_paths)
        if ticket["kind"] != "proposal":
            yielded = {entry["path"] for entry in ticket["yielded"]}
            entries.update(ReservedPath(path, ReservationRole.SOURCE) for path in ticket["files"] if path not in yielded)
            roots = frozenset({ticket["crate"]}) if ticket["kind"] == "structure" and not ticket["files"] else frozenset[str]()
            if not ticket["files"] and not entries and not roots:
                return RefusedReservation(f"{ticket['id']}: empty pipeline footprint")
            return TicketReservation(frozenset(entries), base, crate_roots=roots)
        findings = self.held_findings_for_reservation(ticket)
        if not findings or len(findings) != len(ticket["finding_ids"]):
            return RefusedReservation(f"{ticket['id']}: findings cannot be read")
        plans = ticket_file_renames(findings)
        if isinstance(plans, RefusedReservation):
            return plans
        names: set[str] = set()
        scan_attributes = False
        moves = tuple(move for plan in plans.values() for move in plan)
        for finding in findings:
            entries.add(ReservedPath(finding.path, ReservationRole.SOURCE))
            acquired = self.finding_needs(finding.finding_id, acquired_only=ticket["state"] != "queued")
            entries.update(ReservedPath(path, ReservationRole.NEED) for path in acquired)
            file_moves = plans.get(finding.finding_id, ())
            entries.update(ReservedPath(move.old, ReservationRole.SOURCE) for move in file_moves)
            destinations = self._classify_destinations(
                (*approved_renames.stated_split_destinations(finding.kind, finding.path, finding.after),
                 *(move.new for move in file_moves)), base)
            entries.update(ReservedPath(path, ReservationRole.NEW_DESTINATION) for path in destinations.new)
            entries.update(ReservedPath(path, ReservationRole.EXISTING_DESTINATION) for path in destinations.existing)
            pair = approved_rename(finding.kind, finding.before, finding.after)
            if file_moves:
                names.update(move.old_stem for move in file_moves)
                scan_attributes = True
            elif approved_renames.edits_module_owners(finding.kind, finding.path, finding.after):
                path = PurePosixPath(finding.path)
                names.add(path.parent.name if path.name == "mod.rs" else path.stem)
                scan_attributes = True
            elif isinstance(pair, ApprovedRename):
                names.add(pair.old)
        plan = TicketReservation(frozenset(entries), base, moves, frozenset(names), scan_attributes)
        return self._reserve_references(plan, commits)

    def _reserve_references(self, plan: TicketReservation, commits: frozenset[str]) -> TicketReservation:
        if self._ticket_writer is not None:
            reply = self._path_read(expand={"plan": self._reservation_data(plan), "commits": sorted(commits)})
            return self._decode_reservation(json_object(reply["plan"]))
        entries = set(plan.entries)
        for commit in sorted(commits):
            for name in sorted(plan.reference_names):
                entries.update(ReservedPath(path, ReservationRole.REFERENCE_UPDATE)
                               for path in self.files_naming(commit, name, ("*.rs", "*.md")))
            if plan.scan_path_attributes:
                entries.update(ReservedPath(path, ReservationRole.REFERENCE_UPDATE)
                               for path in self.files_naming(commit, "path"))
        return replace(plan, entries=frozenset(entries))

    def pipeline_footprint(self, ticket: TicketRecord, commits: frozenset[str]) -> frozenset[str]:
        """Return the explicit paths in the ticket plan and its references at the requested commits."""
        if self._ticket_writer is not None:
            reply = json_object(_decision(self._ticket_writer, "reservation-open", ticket["id"], ticket["state"],
                                          ticket["base"], sorted(commits)))
            if "plan" in reply:
                saved = self._decode_reservation(json_object(reply["plan"]))
                return self._reserve_references(saved, commits).paths if reply["search"] else saved.paths
        elif ticket["state"] != "queued":
            return self._reserve_references(self.open_ticket_reservation(ticket), commits).paths
        result = self.reservation_plan(ticket, ticket["base"], commits)
        if isinstance(result, RefusedReservation):
            raise LedgerError(result.reason)
        return result.paths

    def _path_read(self, **selection: object) -> dict[str, object]:
        try:
            if self._ticket_writer is not None and not _rule_request.in_setup():
                with _ticket_session(self._ticket_writer):
                    return _rule_request.read("ticket_paths", repo=str(self.repo), selection=selection)
            return _rule_request.read("ticket_paths", repo=str(self.repo), selection=selection)
        except GitReadFailed:
            raise
        except (OSError, ValueError, style_reader.ReaderError) as error:
            raise LedgerError(str(error)) from error

    def split_destinations(self, finding: HeldFinding, base: str) -> DestinationPaths:
        """Classify the split destinations that the finding names."""
        if self._ticket_writer is not None:
            reply = self._path_read(split={"base": base, "kind": finding.kind,
                                           "path": finding.path, "after": finding.after})
            return DestinationPaths(tuple(cast(list[str], reply["new"])), tuple(cast(list[str], reply["existing"])))
        return self._classify_destinations(
            approved_renames.stated_split_destinations(finding.kind, finding.path, finding.after), base)

    def _classify_destinations(self, paths: Iterable[str], base: str) -> DestinationPaths:
        """Use the ticket base to distinguish new files from ordinary edits."""
        paths = tuple(paths)
        if self._ticket_writer is not None:
            reply = self._path_read(classify={"base": base, "paths": paths})
            return DestinationPaths(tuple(cast(list[str], reply["new"])), tuple(cast(list[str], reply["existing"])))
        if not paths:
            return DestinationPaths()
        tip = self._tip(base or "HEAD")
        new: list[str] = []
        existing: list[str] = []
        for path in paths:
            group = new if isinstance(_file_blob(tip, path), MissingFile) else existing
            group.append(path)
        return DestinationPaths(tuple(new), tuple(existing))

    def ticket_changed_paths(self, ticket: TicketRecord, end: str) -> frozenset[str]:
        """Paths touched by this ticket's own non-merge commits, excluding imported style work.

        End may be a worktree snapshot, so uncommitted ticket edits count as well. Keep reverted paths:
        they were touched by the ticket even when its endpoint trees happen to match.
        """
        if self._ticket_writer is not None:
            return self._ticket_changed_paths(ticket, end, None)
        if not ticket["base"]:
            raise LedgerError(f"{ticket['id']}: changed paths require a ticket base")
        return self._ticket_changed_paths(ticket, end, self._style_branch_tip()[1])

    def _ticket_changed_paths(self, ticket: TicketRecord, end: str, style_tip: str | None) -> frozenset[str]:
        """Read ticket_changed_paths for a ticket with a base, with a style tip the caller already resolved."""
        if self._ticket_writer is not None:
            changed = self._history(self._ticket_writer, {"changed": {
                "ticket": ticket["id"], "base": ticket["base"], "end": end,
                "style": "synced" if style_tip is None else {"resolved": style_tip}}})
            return frozenset(os.fsdecode(bytes(raw)) for raw in cast(list[list[int]], changed))
        else:
            peers = cast(list[tuple[str]], self._connection.execute(
                "SELECT peer.checkpoint FROM ticket_predecessors p JOIN tickets peer "
                + "ON peer.id=CASE WHEN p.ticket=? THEN p.predecessor ELSE p.ticket END "
                + "WHERE (p.ticket=? OR p.predecessor=?) AND peer.checkpoint<>''",
                (ticket["id"], ticket["id"], ticket["id"]),
            ).fetchall())
            imported = {checkpoint for (checkpoint,) in peers if self._is_ancestor(checkpoint, end)}
        revisions = (end, f"^{ticket['base']}", *(f"^{commit}" for commit in sorted(imported)),
                     *((f"^{style_tip}",) if style_tip else ()))
        paths = _git_bytes(self.repo, "log", "--no-merges", "--name-only", "--no-renames", "-z",
                           "--format=", *revisions, "--").stdout
        if paths and not paths.endswith(b"\0"):
            raise LedgerError("unreadable changed paths")
        return frozenset(os.fsdecode(path) for path in paths.split(b"\0") if path)

    def _check_ticket_pair(self, predecessor: TicketRecord, successor: TicketRecord) -> None:
        """Reprove disjointness from fresh rows and resolved tips; any uncertainty refuses the transaction."""
        try:
            style_branch, style_tip = self._style_branch_tip()
            live = {ticket["branch"]: _git(self.repo, "rev-parse", "--verify", f"{ticket['branch']}^{{commit}}")
                    for ticket in (predecessor, successor) if ticket["state"] == "assigned"}
            if style_branch:
                live[style_branch] = style_tip
            commits = {self.synced_commit(), *live.values()}
            for ticket in (predecessor, successor):
                if not ticket["base"] or (ticket["state"] in ("checkpointed", "merged") and not ticket["checkpoint"]):
                    raise LedgerError(f"{ticket['id']}: footprint has no base or checkpoint")
                commits.add(ticket["base"])
                if ticket["checkpoint"]:
                    commits.add(ticket["checkpoint"])
            ends: list[str] = []
            for ticket in (predecessor, successor):
                paths = self._reserve_references(self.open_ticket_reservation(ticket), frozenset(commits)).paths
                end = ticket["checkpoint"] or live[ticket["branch"]]
                if ticket["state"] == "assigned":
                    from scripts.agents import remote

                    location = self.unit_row(ticket["unit"]).worktree
                    worktree = (location.path if isinstance(location, staff.PresentWorktree)
                                and location.machine == remote.local_machine() else self.repo)
                    if worktree.is_dir() and _git(worktree, "rev-parse", "--symbolic-full-name", "HEAD") == ticket["branch"]:
                        end = style_footprint.worktree_commit(worktree, style_footprint.TicketSourcePaths(tuple(sorted(paths))))
                ends.append(end)
            trees = frozenset((*commits, *ends))
            crates = tuple(sorted({crate for commit in trees for crate in self._tip(commit).crate_dirs}, key=len, reverse=True))
            prior, current = (self._reserve_references(self.open_ticket_reservation(ticket), trees)
                              for ticket in (predecessor, successor))
            # The branch check below refuses the pair if the style tip moved after this read.
            waiting = prior.paths | self._ticket_changed_paths(predecessor, ends[0], style_tip)
            selected = current.paths | self._ticket_changed_paths(successor, ends[1], style_tip)
            overlap = ((waiting & protected_ticket_files(selected, crates))
                       | (selected & protected_ticket_files(waiting, crates))
                       | prior.crate_overlap(current, waiting, selected))
            if overlap:
                raise LedgerError("overlap: " + ", ".join(sorted(overlap)))
            if any(_git(self.repo, "rev-parse", "--verify", f"{branch}^{{commit}}") != commit
                   for branch, commit in live.items()):
                raise LedgerError("branch moved during footprint check")
        except GitReadFailed:
            raise
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            raise LedgerError(f"{successor['id']}: waiting for merge: {predecessor['id']}; footprint check: {error}") from error

    def _binding_proof_tickets(self, finding: HeldFinding, commit: str) -> tuple[str, ...]:
        """Tickets whose saved base can prove this finding's rename at commit."""
        return ((finding.build_ticket.ticket,) if isinstance(finding.build_ticket, BuildTicket) else
                tuple(id for id, state, checkpoint in self._linked_tickets(finding)
                      if state == "merged" and checkpoint == commit))

    def _read_applied_check(self, finding: HeldFinding, commit: str) -> AppliedCheck:
        revision = self.selection_revision()
        policy = Path(approved_renames.__file__).with_name("rename_policy.toml")
        reply = self._proof_read("rename_proofs", ids=[finding.finding_id], commit=commit, policy=str(policy),
                                  applied_only={"kind": finding.kind, "path": finding.path, "line": finding.line,
                                                "text": finding.text, "before": finding.before, "after": finding.after})
        if self._held(finding.finding_id) != finding or self.selection_revision() != revision:
            raise ChangedBeforeLock("the finding changed while Rust read its rename proofs; rerun")
        try:
            if "applied" in reply:
                return style_finding.applied_check(reply["applied"])
            row, = map(json_object, json_list(reply["findings"]))
            expected = "absent" if revision is None else {"revision": revision}
            if row["id"] != finding.finding_id or json_object(reply["observed"])["ledger_revision"] != expected:
                raise ChangedBeforeLock("the ledger changed while Rust read finding proofs; rerun")
            return style_finding.applied_check(row["rename_applied"])
        except ChangedBeforeLock:
            raise
        except (KeyError, ValueError, style_reader.ReaderError) as error:
            raise LedgerError(f"cannot decode cargo style finding applied proofs: {error}") from error

    def applied_check(self, finding: HeldFinding, commit: str) -> AppliedCheck:
        """Whether the finding's change is in the code at commit."""
        if self._ticket_writer is not None:
            return self._retry(lambda: self._read_applied_check(finding, commit))
        rename = binding_rename(finding.kind, finding.before, finding.after, finding.line, finding.text)
        if isinstance(rename, BindingRename):
            # Releasing a blocked finding's claim does not discard the merged ticket's
            # scoped proof. A companion rename can have changed its stored line text.
            for id in self._binding_proof_tickets(finding, commit):
                key = (id, finding.path, commit)
                if key in self._binding_proofs:
                    return self._binding_proofs[key].checks.get(rename, NoAppliedCheck("rename"))
                ticket = self._ticket(id)
                if ticket["base"]:
                    before, after = self._commit_file(ticket["base"], finding.path), self._commit_file(commit, finding.path)
                    if not isinstance(before, bytes) or not isinstance(after, bytes):
                        renames = self._binding_renames(ticket, finding.path, commit)
                        unchecked = BindingProof({pair: NoAppliedCheck("rename") for pair in renames}, {}, False, {})
                        source = before.decode(errors="replace") if isinstance(before, bytes) else ""
                        self._binding_proofs[key] = binding_admission_check(source, renames, unchecked, current=after.decode(errors="replace") if isinstance(after, bytes) else "")
                        return self._binding_proofs[key].checks.get(rename, NoAppliedCheck("rename"))
                    # Read ticket membership rather than state: the same proof serves findings already marked built.
                    renames = self._binding_renames(ticket, finding.path, commit)
                    source = before.decode(errors="replace")
                    proof = binding_rename_check(finding.path, source, after.decode(errors="replace"), renames)
                    self._binding_proofs[key] = binding_admission_check(source, renames, proof, current=after.decode(errors="replace"))
                    return self._binding_proofs[key].checks.get(rename, NoAppliedCheck("rename"))
        return applied_check(finding.kind, finding.before, finding.after, finding.path,
                             lambda path: self._commit_file(commit, path))

    def rename_authority(self, finding: HeldFinding) -> approved_renames.AnchoredRenameSource | approved_renames.RenameAnchorUnavailable:
        """The ledger alone resolves the judgment/follow anchor; build bases never replace it."""
        anchor = self.finding_anchor(finding)
        if isinstance(anchor, NeedsJudgment):
            return approved_renames.RenameAnchorUnavailable(anchor.reason)
        source = self._commit_file(anchor.commit, anchor.path)
        if not isinstance(source, bytes):
            return approved_renames.RenameAnchorUnavailable("source anchor file is missing")
        try:
            return approved_renames.AnchoredRenameSource(anchor.commit, anchor.path, anchor.line, source.decode())
        except UnicodeDecodeError:
            return approved_renames.RenameAnchorUnavailable("source anchor file is not UTF-8")

    def local_rename_admission(self, finding: HeldFinding, path: str, source: str | approved_renames.CurrentRenameSourceUnavailable, *,
                               companions: tuple[BindingRename, ...] = ()) -> approved_renames.RenameAdmission:
        """A positive capability or terminal typed refusal, independent of the applied parser."""
        if isinstance(approved_rename(finding.kind, finding.before, finding.after), ApprovedRename):
            return approved_renames.NonLocalReferenceCompanion()
        rename = approved_renames.refactor_rename(finding.kind, finding.before, finding.after, finding.line, finding.text)
        if not isinstance(rename, BindingRename):
            # Qualified item/file operations retain their existing applied-check contract.
            return approved_renames.NonLocalReferenceCompanion()
        return approved_renames.admit_anchored_rename(self.rename_authority(finding), finding.finding_id + ":" + self.finding_input_identity(finding),
                                                      rename, path, source, companions=companions)

    def _built_check(self, finding: HeldFinding, commit: str) -> BuiltEntryEvidence:
        """A built boundary requires current-snapshot admission beside the applied/person proof."""
        if self._ticket_writer is not None:
            return self._held_built_check(finding, commit)
        check = self.applied_check(finding, commit)
        source = self._commit_file(commit, finding.path)
        companions: tuple[BindingRename, ...] = ()
        for identity in self._binding_proof_tickets(finding, commit):
            key = (identity, finding.path, commit)
            if key in self._binding_proofs:
                proof = self._binding_proofs[key]
                companions = tuple(pair for pair, outcome in proof.checks.items() if isinstance(outcome, AppliedInCode))
            if companions:
                break
        current = source.decode(errors="replace") if isinstance(source, bytes) else approved_renames.CurrentRenameSourceUnavailable()
        admission = self.local_rename_admission(finding, finding.path, current, companions=companions)
        if isinstance(admission, OuterBindingBlocked | OuterBindingUnproved):
            return BuiltEntryEvidence(check, admission)
        if isinstance(admission, approved_renames.AdmittedLocalRename):
            if not isinstance(current, str) or not admission.covers(finding.finding_id + ":" + self.finding_input_identity(finding), admission.rename, finding.path, current):
                return BuiltEntryEvidence(check, OuterBindingUnproved("local admission snapshot changed", finding.line, finding.text))
        return BuiltEntryEvidence(check, admission)

    def _check_finding_reply(self, reply: style_finding.FindingReplies, revision: int | None) -> None:
        expected = "absent" if revision is None else {"revision": revision}
        if reply.revision != expected or self.selection_revision() != revision:
            raise ChangedBeforeLock("the ledger changed while Rust read finding proofs; rerun")
        if any(row["status"] == "unknown_finding" for row in reply.rows):
            raise ChangedBeforeLock("a finding changed while Rust read its proof; rerun")

    def _ticket_snapshot_available(self) -> bool:
        return self._ticket_writer is not None and not self._publishing_selection and not self._in_own_transaction()

    def _rust_rename_proofs(self, findings: tuple[HeldFinding, ...], commit: str) -> tuple[dict[str, object], ...]:
        revision = self.selection_revision()
        ids = tuple(finding.finding_id for finding in findings)
        try:
            reply = style_finding.rename_proofs(self.repo, self.database, ids, commit,
                                                ticket=self._proof_read if self._ticket_writer is not None else None)
        except (ChangedBeforeLock, CheckCouldNotRun):
            raise
        except style_reader.ReaderError as error:
            raise CheckCouldNotRun(str(error)) from error
        except (KeyError, ValueError) as error:
            raise LedgerError(str(error)) from error
        self._check_finding_reply(reply, revision)
        if self._requested_findings(ids) != findings:
            raise ChangedBeforeLock("the finding changed while Rust read its rename proofs; rerun")
        return reply.rows

    def _merge_proofs(self, findings: tuple[HeldFinding, ...], checkpoint: str,
                      branch: str) -> tuple[tuple[dict[str, object], ...], bool]:
        revision = self.revision()
        ids = tuple(item.finding_id for item in findings)
        policy = Path(approved_renames.__file__).with_name("rename_policy.toml")
        edits = [{"kind": item.kind, "path": item.path, "line": item.line, "text": item.text,
                  "before": item.before, "after": item.after} for item in findings]
        reply = self._proof_read("build", decision={"checkpoint": {
            "ids": ids, "checkpoint": checkpoint, "policy": str(policy), "edits": edits, "branch": branch,
        }})
        rows = tuple(map(json_object, json_list(reply["findings"])))
        if (tuple(row["id"] for row in rows) != ids or reply["revision"] != revision
                or self._requested_findings(ids) != findings or self.revision() != revision):
            raise ChangedBeforeLock("the findings changed during merge; rerun")
        return rows, reply.get("at_checkpoint") is True

    def _held_built_check(self, finding: HeldFinding, commit: str) -> BuiltEntryEvidence:
        if self._ticket_writer is None and (self._finding_source == style_config.ReaderSource.PYTHON
                                                      or self._connection.in_transaction):
            return self._built_check(finding, commit)
        if self._ticket_writer is not None:
            rows, _ = self._merge_proofs((finding,), commit, "")
            row, = rows
        else:
            row, = self._rust_rename_proofs((finding,), commit)
        return self._built_evidence(row)

    @staticmethod
    def _built_evidence(row: dict[str, object]) -> BuiltEntryEvidence:
        try:
            admission = json_object(row["rename_admission"])
            match admission["status"]:
                case "admitted" | "non_local_reference_companion":
                    permission = BuildAdmissionAllowed()
                case "blocked" | "unproved":
                    permission = style_finding.rename_refusal(admission)
                case status:
                    raise LedgerError(f"cargo style finding returned unknown rename admission {status!r}")
            applied = style_finding.applied_check(row["rename_applied"])
            if "outcome" in row:
                failures: tuple[FindingNotBuilt, ...] = ()
                if "failure" in row:
                    cause = style_finding.applied_check(row["failure"])
                    if isinstance(cause, AppliedInCode):
                        raise LedgerError("the checkpoint reported an applied finding as a failure")
                    failures = (FindingNotBuilt(text(row["id"]), cause),)
                return _CheckedBuild(applied, permission, row["outcome"], failures)
            return BuiltEntryEvidence(applied, permission)
        except (KeyError, style_reader.ReaderError) as error:
            raise LedgerError(f"cannot decode cargo style finding rename proofs: {error}") from error

    @overload
    def proposal_applied_check(self, finding: HeldFinding, commit: str) -> AppliedCheck: ...

    @overload
    def proposal_applied_check(self, finding: tuple[HeldFinding, ...], commit: str) -> dict[str, AppliedCheck]: ...

    def proposal_applied_check(self, finding: HeldFinding | tuple[HeldFinding, ...],
                               commit: str) -> AppliedCheck | dict[str, AppliedCheck]:
        """Read the rename evidence for one proposal in finding order."""
        findings = finding if isinstance(finding, tuple) else (finding,)
        if not findings:
            return {}
        if self._ticket_writer is None and (self._finding_source == style_config.ReaderSource.PYTHON
                                                      or self._connection.in_transaction):
            answers = {item.finding_id: self.applied_check(item, commit) for item in findings}
        else:
            rows = self._rust_rename_proofs(findings, commit)
            try:
                answers = {item.finding_id: style_finding.applied_check(row["rename_applied"])
                           for item, row in zip(findings, rows, strict=True)}
            except (KeyError, style_reader.ReaderError) as error:
                raise LedgerError(f"cannot decode cargo style finding applied proofs: {error}") from error
        return answers if isinstance(finding, tuple) else answers[finding.finding_id]

    @staticmethod
    def _rust_disposition(block: OuterBindingBlocked | OuterBindingUnproved) -> dict[str, object]:
        return {"name": block.name if isinstance(block, OuterBindingBlocked) else "",
                "line": block.line, "text": block.text, "reason": block.reason,
                "kind": "blocked" if isinstance(block, OuterBindingBlocked) else "unproved"}

    def _record_rename_block(self, finding_id: str, block: OuterBindingBlocked | OuterBindingUnproved) -> None:
        """Idempotent structured evidence; the finding remains filed, never built or waived."""
        _ = self._connection.execute(
            "INSERT INTO rename_dispositions(finding_id,name,line,text,kind,reason) VALUES (?,?,?,?,?,?) "
            + "ON CONFLICT(finding_id) DO UPDATE SET name=excluded.name,line=excluded.line,text=excluded.text,"
            + "kind=excluded.kind,reason=excluded.reason "
            + "WHERE name!=excluded.name OR line!=excluded.line OR text!=excluded.text "
            + "OR kind!=excluded.kind OR reason!=excluded.reason",
            (finding_id, block.name if isinstance(block, OuterBindingBlocked) else "", block.line, block.text,
             "blocked" if isinstance(block, OuterBindingBlocked) else "unproved", block.reason),
        )

    def _rust_build_checks(self, checks: tuple[tuple[str, BuiltEntryEvidence], ...]) -> tuple[list[dict[str, object]], tuple[FindingNotBuilt, ...]]:
        results: list[dict[str, object]] = []
        failures: list[FindingNotBuilt] = []
        for identity, evidence in checks:
            if not isinstance(evidence, _CheckedBuild):
                raise LedgerError("missing Rust build outcome")
            results.append({"identity": identity, "outcome": evidence.effect})
            failures.extend(evidence.failures)
        return results, tuple(failures)

    def _write_build_change(self, now: str, effect: dict[str, object]) -> None:
        self._apply_rust_ticket("build-change", {"revision": self.revision(), "recorded_at": now, "effect": effect})

    def _record_build_checks(self, checks: tuple[tuple[str, BuiltEntryEvidence], ...]) -> tuple[FindingNotBuilt, ...]:
        """Record the build evidence inside the caller's transaction."""
        now = _now()
        if checks and self._ticket_source is style_config.ReaderSource.RUST:
            results, failures = self._rust_build_checks(checks)
            self._write_build_change(now, {"recheck": results})
            return failures
        not_built: list[FindingNotBuilt] = []
        for finding_id, evidence in checks:
            check = evidence.outcome
            if isinstance(check, AppliedInCode):
                _ = self._connection.execute("DELETE FROM rename_dispositions WHERE finding_id=?", (finding_id,))
                # A new build clears the person's reading of the old build.
                _ = self._connection.execute(
                    "UPDATE held_findings SET state='built',person_read_by='',built_at=CASE WHEN built_at='' THEN ? ELSE built_at END,updated_at=? WHERE finding_id=?",
                    (now, now, finding_id),
                )
                continue
            if isinstance(check, OuterBindingBlocked | OuterBindingUnproved):
                self._record_rename_block(finding_id, check)
            if isinstance(check, RenameNotApplied | OuterBindingBlocked | OuterBindingUnproved):
                _ = self._connection.execute(
                    "UPDATE held_findings SET build_ticket='',updated_at=? WHERE finding_id=?", (now, finding_id),
                )
            not_built.append(FindingNotBuilt(finding_id, check))
        return tuple(not_built)

    def record_rename_block(self, finding_id: str, block: OuterBindingBlocked | OuterBindingUnproved) -> None:
        """Record the shared proof's blocker without changing ticket membership or finding state."""
        with self._connection:
            if self._ticket_source is style_config.ReaderSource.RUST:
                if not self._connection.in_transaction:
                    _ = self._connection.execute("BEGIN IMMEDIATE")
                self._write_build_change(_now(), {"block": {"identity": finding_id, "disposition": self._rust_disposition(block)}})
                return
            self._record_rename_block(finding_id, block)

    def record_gate_rename_refusals(self, ticket: str, refusals: Sequence[tuple[str, str]]) -> None:
        """Keep applied proof failures for the gate without changing binding admission."""
        with self._connection:
            if self._ticket_source is style_config.ReaderSource.RUST:
                if not self._connection.in_transaction:
                    _ = self._connection.execute("BEGIN IMMEDIATE")
                self._write_build_change(_now(), {"gate": {"ticket": ticket, "refusals": refusals}})
                return
            _ = self._connection.execute(
                "DELETE FROM rename_gate_refusals WHERE ticket=? AND finding_id NOT IN (SELECT value FROM json_each(?))",
                (ticket, json.dumps([finding for finding, _ in refusals])),
            )
            _ = self._connection.executemany(
                "INSERT INTO rename_gate_refusals VALUES (?,?,?) ON CONFLICT(ticket,finding_id) DO UPDATE SET reason=excluded.reason "
                + "WHERE reason!=excluded.reason", [(ticket, finding, reason) for finding, reason in refusals],
            )

    def _file_at(self, commit: str, path: str) -> bytes | Folder | MissingFile:
        """Read file bytes or identify a folder or missing path. Raise Git errors."""
        if self._maintaining_findings:
            self._finding_objects.update(self._tip(commit).blobs[name] for name in (path,) if name in self._tip(commit).blobs)
        if isinstance(self.git_cache, GitReadCache):
            return self.git_cache.file(commit, path)
        blob = _file_blob(self._tip(commit), path)
        if not isinstance(blob, str):
            return blob
        return _git_bytes(self.repo, "cat-file", "blob", blob).stdout

    def _ticket_arrived(self, ticket: TicketRecord, target: TicketState, commit: str = "", branch: str = "",
                        reservation: tuple[str, str] = ("", "")) -> bool:
        """Check state, repeats and predecessor order from ledger rows, before any Git proof."""
        if self._ticket_writer is not None:
            if target == "checkpointed":
                return bool(_decision(self._ticket_writer, "checkpoint", {"arrived": [ticket["id"], commit, reservation]}))
            if target != "merged":
                raise LedgerError(f"{ticket['id']}: unexpected arrival check for {target}")
            if _decision(self._ticket_writer, "pipeline-merged", ticket["id"]):
                return True
        else:
            state = ticket["state"]
            if state == target:
                if target == "assigned" and ticket["branch"] != branch:
                    raise LedgerError(f"{ticket['id']}: assigned to branch {ticket['branch']}")
                if target == "assigned":
                    _check_ref_format(self.repo, branch)
                if target == "checkpointed" and reservation[0]:
                    held = self._ticket_reservation(ticket["id"])
                    if held[0] and held != reservation:
                        raise LedgerError(f"{ticket['id']}: checkpointed holding the reservation of phase {held[1]} in {held[0]}")
                    # A repeat stores the reservation an earlier checkpoint did not name.
                    return ticket["checkpoint"] == commit and held == reservation
                if target == "checkpointed":
                    return ticket["checkpoint"] == commit
                return True
            predecessor = {"assigned": "queued", "checkpointed": "assigned", "merged": "checkpointed"}
            if (target == "dropped" and state in ("merged", "dropped")) or (target != "dropped" and predecessor.get(target) != state):
                raise LedgerError(f"{ticket['id']}: cannot become {target} from {state}")
        if target == "assigned":
            active = self._assignment_predecessors(ticket)
            assigned = tuple(peer for peer in active if peer["state"] == "assigned")
            waiting = sum(peer["state"] == "checkpointed" for peer in active)
            if waiting >= 2 or (assigned and len(assigned) >= self._ticket_capacity(ticket["unit"])):
                held = assigned[0] if assigned else active[0]
                raise LedgerError(f"{ticket['id']}: unit {ticket['unit']} already has {held['id']} in state {held['state']}")
        if target == "merged":
            waiting = self._ticket_merge_predecessors(ticket)
            if waiting:
                raise LedgerError(f"{ticket['id']}: waiting for predecessor {waiting[0]} to merge")
        return False

    def _ticket_capacity(self, unit: str) -> int:
        """Read the assigned-ticket limit from the unit's production document."""
        row = self.unit_row(unit)
        parent = self.staff_resolver().record.parent_of(row)
        if parent is None or not isinstance(parent.doc, (staff.LiveDoc, staff.WrappedDoc)):
            raise style_config.StyleConfigError(f"{row.name}: no parent production document")
        return style_config.read_config(parent.doc.path).assignment(row.name).open_tickets

    def _ticket_merge_predecessors(self, ticket: TicketRecord) -> tuple[str, ...]:
        """Return waiting checkpoints that the ticket's checkpoint contains."""
        if self._ticket_writer is not None:
            showrunner = bool(ticket["checkpoint"]) and self.unit_row(ticket["unit"]).kind == "showrunner"
            candidates = _decision(self._ticket_writer, "pipeline-merge", ticket["unit"], ticket["id"], ticket["checkpoint"], showrunner)
            return tuple(cast(list[str], self._pipeline_history(predecessors=candidates))) if candidates else ()
        if not ticket["checkpoint"] or self.unit_row(ticket["unit"]).kind == "showrunner":
            return ()
        peers = cast(list[tuple[str, str]], self._connection.execute(
            "SELECT id,checkpoint FROM tickets WHERE unit=? AND id<>? AND state='checkpointed' ORDER BY length(id),id",
            (ticket["unit"], ticket["id"]),
        ).fetchall())
        # Unchanged tickets can share one commit. Keep their existing assignment order.
        older = {row[0] for row in cast(list[tuple[str]], self._connection.execute(
            "SELECT predecessor FROM ticket_predecessors WHERE ticket=?", (ticket["id"],),
        ).fetchall())}
        return tuple(id for id, checkpoint in peers if (id in older if checkpoint == ticket["checkpoint"]
                     else self._is_ancestor(checkpoint, ticket["checkpoint"])))

    def _assignment_predecessors(self, ticket: TicketRecord) -> tuple[Mapping[str, str], ...]:
        """Return open peers for ordinary tickets; bulk tickets share their showrunner."""
        if (isinstance(self.ticket_batch_owner(ticket["id"]), BatchOwner)
                and self.unit_row(ticket["unit"]).kind == "showrunner"):
            return ()
        return tuple({"id": peer["id"], "state": peer["state"], "branch": peer["branch"],
                      "base": peer["base"], "checkpoint": peer["checkpoint"]}
                     for peer in self.ticket_open(ticket["unit"]))

    def _ticket_decision(self, action: str, *inputs: object) -> object:
        assert self._ticket_writer is not None
        result = _decision(self._ticket_writer, action, *inputs)
        if isinstance(result, dict):
            failure = cast(dict[str, object], result)
            raise GitReadFailed(("git", "-C", str(self.repo), *cast(list[str], failure["git"])),
                                cast(int, failure["status"]), str(failure["stderr"]))
        if isinstance(result, list) and len(cast(list[object], result)) == 1:
            batch, = cast(list[str | None], result)
            raise TicketBatchMismatch(str(inputs[0]), BatchOwner(batch) if batch else UNBATCHED_TICKET)
        return cast(object, result)

    def _ticket_transition(self, id: str, target: TicketState, commit: str = "", branch: str = "",
                           reservation: tuple[str, str] = ("", ""), *,
                           required_owner: BatchOwner | UnrestrictedTicketOwner = _UNRESTRICTED_TICKET_OWNER,
                           required_state: TicketState | AnyAllowedTicketState = _ANY_ALLOWED_TICKET_STATE,
                           ) -> TicketMergeResult:
        """Move the ticket to target. A proposal merge returns each of its findings that stays filed.

        A checkpoint stores the reservation's run folder and phase in the same write as its state.

        The git work runs before the write lock; if the rows it read change before the lock, the move starts again.
        """
        assignment_tip = ""

        predecessors: dict[str, str | None] = {}

        def arrived(ticket: TicketRecord, *, locked: bool = False) -> bool:
            """Whether the ticket is already at target; refuses a move its state does not allow."""
            nonlocal assignment_tip, predecessors
            if self._ticket_writer is not None and target == "assigned":
                bulk = self.unit_row(ticket["unit"]).kind == "showrunner"
                args = (str(self.repo), id, branch, bulk)
                result = self._ticket_decision("pipeline-assign", *args, None, locked)
                if result is None:
                    result = self._ticket_decision("pipeline-assign", *args, self._ticket_capacity(ticket["unit"]), locked)
                if result is True:
                    _ = self.open_ticket_reservation(ticket)
                    return True
                assignment_tip, predecessors = cast(tuple[str, dict[str, str | None]], result)
                return False
            if self._ticket_writer is not None and target == "dropped":
                return bool(self._ticket_decision("pipeline-drop", id,
                            required_state if isinstance(required_state, str) else None,
                            required_owner.batch if isinstance(required_owner, BatchOwner) else None))
            if isinstance(required_state, str) and ticket["state"] != required_state:
                raise LedgerError(f"{id}: expected a {required_state} ticket, found {ticket['state']}")
            if target in ("dropped", "merged"):
                self._check_publication_mutation(id)
            if target == "checkpointed" and self._ticket_writer is not None:
                _ = _decision(self._ticket_writer, "checkpoint", {"publication": [id, ticket["branch"], commit, reservation]})
            elif target == "checkpointed":
                publication = self.pending_publication(ticket["branch"])
                if (isinstance(publication, PendingPublication) and publication.ticket == id
                        and (commit, *reservation) != (publication.commit, publication.session_dir, publication.phase)):
                    self._check_publication_mutation(id)
            if isinstance(required_owner, BatchOwner):
                owner = self.ticket_batch_owner(id)
                if owner != required_owner:
                    raise TicketBatchMismatch(id, owner)
            already = self._ticket_arrived(ticket, target, commit, branch, reservation)
            if target == "checkpointed" or (already and target == "assigned"):
                _ = self.open_ticket_reservation(ticket)
            if target == "checkpointed":
                self.check_blocked_needs(ticket)
            if already:
                return True
            if target == "checkpointed":
                if self._ticket_writer is not None:
                    _ = self._history(self._ticket_writer, {"progress": [id, ticket["state"], ticket["checkpoint"], commit, ticket["branch"]]})
                elif ticket["state"] == "checkpointed" and ticket["checkpoint"] != commit:
                    if not self._is_ancestor(ticket["checkpoint"], commit):
                        raise LedgerError(f"{id}: checkpointed at {ticket['checkpoint']}")
                    branch_tip = _git(self.repo, "rev-parse", "--verify", f"{ticket['branch']}^{{commit}}")
                    if not self._is_ancestor(commit, branch_tip):
                        raise LedgerError(f"{id}: checkpoint {commit[:7]} is not on {ticket['branch']}")
                self._check_checkpoint_cells(id, commit)
            if target == "assigned":
                try:
                    _check_ref_format(self.repo, branch)
                except GitReadFailed:
                    raise
                except LedgerError as error:
                    raise LedgerError(f"{id}: cannot assign: invalid branch {branch}") from error
                active = self._assignment_predecessors(ticket)
                if active:
                    try:
                        assignment_tip = _git(self.repo, "rev-parse", "--verify", f"{branch}^{{commit}}")
                    except GitReadFailed:
                        raise
                    except LedgerError as error:
                        raise LedgerError(f"{id}: cannot resolve branch {branch}; waiting for merge: "
                                          + f"{active[0]['id']} checkpointed at {active[0]['checkpoint']}; assignment refused") from error
                    if len(active) == 1 and active[0]["state"] == "checkpointed" and assignment_tip != active[0]["checkpoint"]:
                        raise LedgerError(f"{id}: branch must start at waiting checkpoint {active[0]['checkpoint']}")
            return False

        def attempt() -> TicketMergeResult:
            snapshot = target == "assigned" and self._ticket_snapshot_available()
            planning = target == "checkpointed" and self._ticket_snapshot_available()
            revision = self.revision() if snapshot or planning or (target == "merged" and self._ticket_writer is not None) else None
            ticket = self._ticket(id)
            predecessors.clear()
            if arrived(ticket):
                return ()
            checkpoint = commit if target == "checkpointed" else ticket["checkpoint"]
            building = target == "merged" and ticket["kind"] == "proposal"
            findings = self.filed_build_findings(id) if building else ()
            proofs: tuple[dict[str, object], ...] = ()
            if target == "merged":
                at_checkpoint = False
                if self._ticket_writer is not None:
                    branch_name = self._style_branch_name()
                    if findings:
                        proofs, at_checkpoint = self._merge_proofs(findings, checkpoint, branch_name)
                    _ = self._history(self._ticket_writer, {"merge_branch": [id, checkpoint, branch_name, at_checkpoint]})
                else:
                    style_branch, branch_tip = self._style_branch_tip()
                    if not branch_tip or not self._is_ancestor(checkpoint, branch_tip):
                        raise LedgerError(f"{id}: checkpoint {checkpoint[:7]} is not on {style_branch or 'the style branch'}")
            restamps = self.checkpoint_restamps(ticket, checkpoint) if target in ("checkpointed", "merged") else NoRestamps()
            actual = _NO_CHECKPOINT_EDITS
            prepared = None
            if (planning and self._ticket_writer is not None
                    and isinstance(restamps, _StyleTipRestamps)):
                saved = _decision(self._ticket_writer, "reservation-at-tip", id)
                if isinstance(saved, str):
                    prepared = self._decode_reservation(saved)
            if target == "checkpointed" and prepared is None:
                plan = self.open_ticket_reservation(ticket)
                if self._ticket_writer is not None:
                    base, inspect_paths = self._checkpoint_base(self._ticket_writer, ticket, plan, checkpoint, False)
                else:
                    base = ticket["base"] or plan.base
                    inspect_paths = checkpoint != base
                if inspect_paths:
                    actual = self.ticket_changed_paths({**ticket, "base": base}, checkpoint)
            if proofs:
                checks = tuple((finding.finding_id, self._built_evidence(row))
                               for finding, row in zip(findings, proofs, strict=True))
            else:
                checks = tuple((finding.finding_id, self._built_check(finding, checkpoint)) for finding in findings)
            carry = self.binding_carry_forward(ticket, checkpoint) if building else BindingCarryForward()
            not_built: list[FindingNotBuilt] = []
            holder_release_pending = ""
            assignment_error = None
            if snapshot or (planning and prepared is None):
                if target == "assigned":
                    try:
                        prepared = self.check_assignment_paths(ticket, branch)
                    except ChangedBeforeLock:
                        raise
                    except LedgerError as error:
                        # The worktree check precedes a reservation refusal in the write transaction.
                        assignment_error = error
                else:
                    prepared = self._reservation_change(ticket, self.open_ticket_reservation(ticket),
                                                        checkpoint=checkpoint, actual=sorted(actual))
            with self._write_transaction(immediate=True):
                current = self._ticket(id)
                # An unchanged revision preserves the empty peer set. Active peers need fresh branch tips.
                changed = revision is not None and revision != self.revision()
                reuse = snapshot and not assignment_tip and current == ticket and not changed
                if not reuse and arrived(current, locked=True):
                    return ()
                # A removal recorded since the read moves the boundary that decides which verdicts carry.
                if (current != ticket or changed
                        or (building and self.filed_build_findings(id) != findings)
                        or (building and self._ticket_writer is None and self.binding_carry_forward(ticket, checkpoint) != carry)
                        or (isinstance(restamps, CheckpointRestamps)
                            and (self.latest_ticket_judgments(id) != restamps.latest
                                 or self._removals(restamps.latest) != restamps.removals))):
                    raise ChangedBeforeLock(f"{id}: the ticket changed while it became {target}; rerun")
                if target == "merged" and self._ticket_writer is not None:
                    release_error = None
                    try:
                        pending = self._capture_holder_releases(ticket)
                    except _HolderReleaseCheckRefused as error:
                        pending = None
                        release_error = str(error)
                    action, holder_release_pending = cast(tuple[str, str], _decision(
                        self._ticket_writer, "pipeline-release", id, pending is not None, release_error))
                    if action == "defer":
                        assert pending is not None
                        self._connection.rollback()
                        return pending
                elif target == "merged":
                    try:
                        pending = self._capture_holder_releases(ticket)
                    except _HolderReleaseCheckRefused as error:
                        holder_release_pending = f"ticket {id}: holder releases stay pending: {error}"
                    else:
                        if pending is not None:
                            self._connection.rollback()
                            return pending
                verdicts = (restamps.carried if isinstance(restamps, CheckpointRestamps) else ()) + carry.verdicts
                if target == "checkpointed" and self._ticket_source is style_config.ReaderSource.RUST:
                    request = self._checkpoint_request(ticket, checkpoint, reservation, self.open_ticket_reservation(ticket), actual, prepared)
                    request.update(recorded_at=_now(), restamps=[asdict(row) for row in verdicts])
                    self._apply_rust_ticket("checkpoint", request)
                    self._check_ticket_pipelines(ticket["unit"])
                    return ()
                if target == "merged" and self._ticket_source is style_config.ReaderSource.RUST:
                    self._check_ticket_pipelines(ticket["unit"])
                    failures = self._merge_rust_ticket(ticket, verdicts, carry, checks)
                    self._check_ticket_pipelines(ticket["unit"])
                    if holder_release_pending:
                        return MergedWithPendingHolderRelease(failures, holder_release_pending)
                    return failures
                for verdict in verdicts:
                    _ = self._connection.execute(
                        'INSERT INTO judgments(rule,rule_blob,input_scope,input_fingerprint,path,"commit",verdict,verdict_detail,ticket,worker,recorded_at,declared_scope,read_files,generation) '
                        + 'SELECT rule,rule_blob,?,?,path,?,verdict,verdict_detail,ticket,worker,?,declared_scope,read_files,generation FROM active_judgments WHERE id=? '
                        + 'ON CONFLICT(rule,path,"commit",rule_blob,input_scope,input_fingerprint,ticket,worker) '
                        + 'DO UPDATE SET verdict=excluded.verdict,verdict_detail=excluded.verdict_detail,'
                        + 'recorded_at=excluded.recorded_at,declared_scope=excluded.declared_scope,read_files=excluded.read_files,generation=excluded.generation '
                        + 'WHERE judgments.generation!=excluded.generation',
                        (verdict.scope, verdict.fingerprint, checkpoint, _now(), verdict.judgment_id),
                    )
                for moved in carry.findings:
                    _ = self._connection.execute(
                        "UPDATE held_findings SET path=?,line=?,text=?,followed_from=?,followed_from_line=?,followed_from_commit=?,followed_at=?,updated_at=? "
                        + "WHERE finding_id=?",
                        (moved.finding.path, moved.line, moved.text, moved.finding.path, moved.finding.line,
                         self._coordinate_commit(moved.finding), checkpoint, _now(), moved.finding.finding_id),
                    )
                if building:
                    not_built.extend(self._record_build_checks(checks))
                if target == "dropped":
                    if self._ticket_source is style_config.ReaderSource.RUST:
                        batch = required_owner.batch if isinstance(required_owner, BatchOwner) else None
                        self._apply_rust_ticket("recover" if batch is not None else "drop", {
                            "id": id, "state": ticket["state"], "batch": batch, "recorded_at": _now(),
                        })
                    else:
                        if ticket["kind"] == "proposal":
                            _ = self._connection.execute(
                                "UPDATE held_findings SET build_ticket='',updated_at=? WHERE build_ticket=? AND state='filed'",
                                (_now(), id),
                            )
                        _ = self._connection.execute("UPDATE tickets SET state='dropped',updated_at=? WHERE id=?", (_now(), id))
                    self._queue_ticket_drop(ticket)
                elif target == "assigned":
                    self._remember_assigned_worktree(ticket, branch)
                    if assignment_error is not None:
                        raise assignment_error
                    self._assign_ticket(ticket, branch, assignment_tip, prepared, predecessors)
                else:
                    # Check the pipeline before merge removes the successor from the open set.
                    if target == "merged":
                        self._check_ticket_pipelines(ticket["unit"])
                    _ = self._connection.execute(
                        "UPDATE tickets SET state=?,branch=?,checkpoint=?,updated_at=? WHERE id=?",
                        (target, ticket["branch"], checkpoint, _now(), id),
                    )
                if target == "checkpointed":
                    self._refresh_reservation(self._ticket(id), self.open_ticket_reservation(ticket), actual=actual)
                self._check_ticket_pipelines(ticket["unit"])
                if target == "checkpointed" and reservation[0]:
                    _ = self._connection.execute("UPDATE tickets SET reservation_session_dir=?,reservation_phase=? WHERE id=?",
                                                 (*reservation, id))
            if holder_release_pending:
                return MergedWithPendingHolderRelease(tuple(not_built), holder_release_pending)
            return tuple(not_built)

        if self._ticket_writer is not None and target in ("checkpointed", "merged") and not self._connection.in_transaction:
            with _ticket_session(self._ticket_writer):
                result = self._retry(attempt)
        else:
            result = self._retry(attempt)
        if target in ("assigned", "merged", "dropped"):
            self.style_counts.changed(staff.StaffId(self._ticket(id)["unit"]))
        if target == "dropped" and self._ticket_writer is not None:
            if _decision(self._ticket_writer, "pipeline-cleanup", id, required_state == "queued"):
                self._drop_ticket_phases(self._ticket(id))
        elif target == "dropped" and required_state != "queued":
            ticket = self._ticket(id)
            if ticket["branch"]:
                self._drop_ticket_phases(ticket)
        return result

    def _merge_rust_ticket(self, ticket: TicketRecord, verdicts: tuple[CarriedVerdict, ...], carry: BindingCarryForward,
                           checks: tuple[tuple[str, BuiltEntryEvidence], ...]) -> tuple[FindingNotBuilt, ...]:
        results, failures = self._rust_build_checks(checks)
        self._apply_rust_ticket("merge", {
            "id": ticket["id"], "checkpoint": ticket["checkpoint"], "revision": self.revision(),
            "recorded_at": _now(), "restamps": [asdict(row) for row in verdicts], "checks": results,
            "moves": [{"identity": item.finding.finding_id, "path": item.finding.path, "old_line": item.finding.line,
                       "from_commit": cast(FindingAnchor, self._finding_anchors[item.finding]).commit, "line": item.line, "text": item.text}
                      for item in carry.findings],
        })
        return failures

    @staticmethod
    def _checkpoint_base(writer: style_reader.TicketWriter, ticket: TicketRecord, plan: TicketReservation,
                         commit: str, publish: bool) -> tuple[str, bool]:
        return cast(tuple[str, bool], _decision(writer, "checkpoint", {"base": [ticket["base"], plan.base, commit, publish]}))

    def _checkpoint_request(self, ticket: TicketRecord, checkpoint: str, reservation: tuple[str, str],
                            previous: TicketReservation, actual: frozenset[str],
                            plan: TicketReservation | None = None) -> dict[str, object]:
        if plan is None:
            candidate: TicketRecord = {**ticket, "state": "checkpointed", "checkpoint": checkpoint}
            plan = self._updated_reservation(candidate, previous, actual=actual)
            self._check_reservation_update(candidate, previous, plan)
        return {"id": ticket["id"], "branch": ticket["branch"], "candidate": checkpoint,
                "session_dir": reservation[0], "phase": reservation[1], "revision": self.revision(),
                "plan": self._reservation_json(plan)}

    def _assign_ticket(self, ticket: TicketRecord, branch: str, tip: str, plan: TicketReservation | None,
                       predecessors: dict[str, str | None]) -> None:
        id = ticket["id"]
        if plan is None:
            plan = self.check_assignment_paths(ticket, branch)
        if self._ticket_source is style_config.ReaderSource.RUST:
            self._apply_rust_ticket("assign", {
                "id": id, "branch": branch, "tip": tip, "predecessors": predecessors,
                "plan": self._reservation_json(plan), "recorded_at": _now(),
            })
            return
        for peer in self._assignment_predecessors(ticket):
            base = None
            if peer["state"] == "assigned" and not peer["base"]:
                base = tip if peer["branch"] == branch else _git(
                    self.repo, "rev-parse", "--verify", f"{peer['branch']}^{{commit}}")
            predecessors[peer["id"]] = base
        self._save_reservation(id, plan)
        self._acquire_blocked_needs(ticket)
        if predecessors:
            _ = self._connection.executemany("INSERT INTO ticket_predecessors VALUES (?,?)",
                                             [(id, peer_id) for peer_id in predecessors])
            _ = self._connection.execute("UPDATE tickets SET base=? WHERE id=?", (tip, id))
            for peer_id, base in predecessors.items():
                if base is not None:
                    _ = self._connection.execute("UPDATE tickets SET base=? WHERE id=?", (base, peer_id))
        _ = self._connection.execute("UPDATE tickets SET state='assigned',branch=?,updated_at=? WHERE id=?",
                                     (branch, _now(), id))

    def _queue_ticket_drop(self, ticket: TicketRecord) -> None:
        """Save the owner's run in the transaction that drops the ticket."""
        if self._ticket_writer is not None:
            if not _decision(self._ticket_writer, "claim-drop-queue", ticket["branch"]):
                return
        elif not ticket["branch"]:
            return
        self._queue_drop_owner(ticket["id"], ticket["unit"])

    def _queue_drop_owner(self, identity: str, unit: str) -> None:
        owner = self.staff_resolver().record.by_id(staff.StaffId(unit))
        run = str(owner.run.path) if owner is not None and isinstance(owner.run, staff.OpenRun) else ""
        self._write_row(
            "berth-drops-table",
            "CREATE TABLE IF NOT EXISTS pending_ticket_drops (ticket TEXT PRIMARY KEY REFERENCES "
            + "tickets(id), run TEXT NOT NULL, phase_run TEXT NOT NULL DEFAULT '', phase TEXT NOT NULL "
            + "DEFAULT '')",
            (),
        )
        self._write_row(
            "berth-queue-drop",
            "INSERT OR IGNORE INTO pending_ticket_drops(ticket,run) VALUES (?,?)",
            (identity, run),
        )

    def _drop_ticket_phases(self, ticket: TicketRecord) -> None:
        """Only one retry can change the pending phase at a time."""
        with exclusive(self.database.with_suffix(".drop.lock")):
            self._finish_ticket_drop(ticket)

    def _finish_ticket_drop(self, ticket: TicketRecord) -> None:
        """Retry the recorder command before releasing any claim."""
        from scripts.direct import phase_reservation, recorder_state

        id = ticket["id"]
        with self._write_transaction(immediate=True):
            self._queue_ticket_drop(ticket)
            if self._ticket_writer is not None:
                saved, pending_run, pending_phase = cast(tuple[str, str, str], _decision(self._ticket_writer, "claim-drop", id))
            else:
                saved, pending_run, pending_phase = cast(tuple[str, str, str], self._connection.execute(
                    "SELECT run,phase_run,phase FROM pending_ticket_drops WHERE ticket=?", (id,)).fetchone())
        session, checkpoint = self._ticket_reservation(id)
        writer = self._ticket_writer
        if writer is not None:
            recover, clear_reference = cast(tuple[bool, bool], _decision(writer, "claim-drop-checkpoint", session, checkpoint))
        else:
            recover, clear_reference = bool(session and checkpoint), bool(session or checkpoint)
        if recover:
            checkpoint_folder = phase_reservation.phase_directory(Path(session), checkpoint)
            held = phase_reservation.saved_ticket_checkpoint(checkpoint_folder, id)
            if held is not None and held.worktree is not None:
                self._save_phase_claim(id, held.reservation_id, held.worktree, checkpoint_folder, "dropped")
        claims: list[tuple[str, str, str, str]] = []
        if self._ticket_writer is not None or self._has_berth_table("ticket_berth_claims"):
            if self._ticket_writer is not None:
                claims = cast(list[tuple[str, str, str, str]], _decision(self._ticket_writer, "claim-dropped", id))
            else:
                has_work = self._has_berth_table("ticket_berth_claim_work")
                claims = cast(list[tuple[str, str, str, str]], self._connection.execute(
                    "SELECT c.reservation,c.worktree,"
                    + ("COALESCE(w.directory,''),COALESCE(w.work_name,'') " if has_work else "'','' ")
                    + "FROM ticket_berth_claims c "
                    + ("LEFT JOIN ticket_berth_claim_work w USING(reservation) " if has_work else "")
                    + "WHERE c.ticket=? AND c.released=0", (id,)).fetchall())
        runs = {phase_reservation.run_directory(Path(directory)) for _, _, directory, _ in claims if directory}
        if writer is not None:
            selected, retry = cast(tuple[list[str], tuple[str, str] | None], _decision(
                writer, "claim-drop-runs", saved, pending_run, pending_phase, list(map(str, runs))))
            runs.update(map(Path, selected))
            if retry is not None:
                self._record_phase_drop(ticket, Path(retry[0]), retry[1])
        else:
            if saved:
                runs.add(Path(saved))
            if pending_phase:
                self._record_phase_drop(ticket, Path(pending_run), pending_phase)
        for run in runs:
            state = recorder_state.read_state(run / recorder_state.STATE_FILENAME)
            owner = state.get("owner_staff_id")
            phases = recorder_state.open_phases(state)
            if writer is not None:
                phase_ids = cast(list[object], _decision(writer, "claim-drop-phases", id, ticket["unit"],
                                                         str(run), owner, phases, None))
            else:
                if owner != ticket["unit"]:
                    raise LedgerError(f"ticket {id}: cannot confirm the phase owner in {run}")
                phase_ids = [phase.get("id") for phase in phases if phase.get("title") == id]
            for phase_id in phase_ids:
                if writer is not None:
                    phase_id = str(_decision(writer, "claim-drop-id", id, str(run), phase_id))
                elif not isinstance(phase_id, str) or not phase_id:
                    raise LedgerError(f"ticket {id}: missing phase ID in {run}")
                folder = phase_reservation.phase_directory(run, phase_id)
                # The edit hook can save the phase record even if the ledger write fails.
                claim: str | None = phase_reservation.saved_ticket_claim(folder, id, publishing=True)
                if writer is not None:
                    claim = cast(str | None, _decision(writer, "claim-drop-recover", claim, [(r[0], r[2]) for r in claims]))
                elif claim and any(row[0] == claim and row[2] for row in claims):
                    claim = None
                if claim:
                    root = phase_reservation.phase_worktree(folder).root
                    self._save_phase_claim(id, claim, root, folder, "dropped")
                    name = phase_reservation.read_phase_work_name(folder, staff.caller_identity(), root=root)
                    claims = [row for row in claims if row[0] != claim]
                    claims.append((claim, str(root), str(folder), name))
                with self._connection:
                    self._write_row(
                        "berth-pending-phase",
                        "UPDATE pending_ticket_drops SET phase_run=?,phase=? WHERE ticket=?",
                        (str(run), phase_id, id),
                    )
                self._record_phase_drop(ticket, run, phase_id)
        for reservation, worktree, directory, name in claims:
            folder = Path(directory) if directory else None
            if writer is not None and folder is not None:
                open_ids = recorder_state.read_open_phase_ids(phase_reservation.run_directory(folder))
                if open_ids:
                    _ = _decision(writer, "claim-drop-open", id, str(folder), phase_reservation.phase_name(folder),
                                  [phase_reservation.phase_directory_name(value) for value in open_ids])
            elif folder is not None and any(
                    phase_reservation.phase_directory_name(phase_id) == phase_reservation.phase_name(folder)
                    for phase_id in recorder_state.read_open_phase_ids(phase_reservation.run_directory(folder))):
                raise LedgerError(f"ticket {id}: phase {folder} is still open")
            release = self._release_berth_claim(f"ticket {id}", reservation, Path(worktree), name, keep_work=True)
            if writer is not None:
                _ = _decision(writer, "claim-drop-release", release.still_held, release.line)
            elif release.still_held:
                raise LedgerError(f"{release.line}. Retry ticket drop.")
            if folder is not None:
                _ = phase_reservation.clear(folder, repo=Path(worktree), dropped_claim=(id, reservation))
            with self._connection:
                self._write_row(
                    "berth-drop-claim",
                    "UPDATE ticket_berth_claims SET released=1 WHERE reservation=? AND ticket=?",
                    (reservation, id),
                )

        # A retry can reach this transaction after clear() removed the phase record.
        with self._write_transaction(immediate=True):
            if clear_reference:
                self._write_row(
                    "berth-clear-phase",
                    "UPDATE tickets SET reservation_session_dir='',reservation_phase='' WHERE id=? AND "
                    + "reservation_session_dir=? AND reservation_phase=?",
                    (id, session, checkpoint),
                )
            self._write_row(
                "berth-finish-drop",
                "DELETE FROM pending_ticket_drops WHERE ticket=?",
                (id,),
            )

    def _record_phase_drop(self, ticket: TicketRecord, run: Path, phase_id: str) -> None:
        from scripts.direct import recorder_state

        id = ticket["id"]
        state = recorder_state.read_state(run / recorder_state.STATE_FILENAME)
        if self._ticket_writer is not None:
            _ = _decision(self._ticket_writer, "claim-drop-phases", id, ticket["unit"], str(run),
                          state.get("owner_staff_id"), recorder_state.open_phases(state), phase_id)
        elif state.get("owner_staff_id") != ticket["unit"] or any(
                phase.get("id") == phase_id and phase.get("title") != id for phase in recorder_state.open_phases(state)):
            raise LedgerError(f"ticket {id}: cannot confirm the owner of phase {phase_id} in {run}")
        scripts = Path(__file__).resolve().parents[1]
        result = subprocess.run([str(scripts / "lib/py"), str(scripts / "direct/progress_history.py"),
                                 "drop-phase", "--ledger-release", "--session-dir", str(run), "--phase-id", phase_id,
                                 "--reason", f"Style ticket {id} dropped."],
                                capture_output=True, text=True, check=False)
        if result.returncode:
            raise LedgerError(f"ticket {id}: cannot drop phase {phase_id}: {result.stderr.strip()}")
        with self._connection:
            self._write_row(
                "berth-finish-phase",
                "UPDATE pending_ticket_drops SET phase_run='',phase='' WHERE ticket=?",
                (id,),
            )

    @_ticket_operation("assign")
    def ticket_assign(self, id: str, branch: str) -> None:
        branch = "refs/heads/" + branch.removeprefix("refs/heads/")
        _ = self._ticket_transition(id, "assigned", branch=branch)

    def assign_refill_ticket(self, id: str, branch: str) -> RefusedReservation | None:
        """Assign the ticket or skip it and return the reservation refusal."""
        try:
            self.ticket_assign(id, branch)
        except TicketReservationRefused as error:
            refusal = RefusedReservation(str(error))
            self.skip_refused_ticket(id, refusal.reason)
            return refusal
        return None

    def skip_refused_ticket(self, id: str, reason: str) -> None:
        """Release a refused queued ticket and report its reason."""
        self.ticket_drop(id, queued_only=True)
        print(f"skipped {id}: {reason}")

    @_ticket_operation("base")
    def ticket_base(self, id: str) -> str:
        """Remember the assigned branch's start before publishing its first phase."""
        ticket = self._ticket(id)
        if self._ticket_writer is not None:
            stored, base = cast(tuple[bool, str], self._ticket_decision("pipeline-base", id, False, str(self.repo)))
            if stored:
                return base
        else:
            if ticket["base"]:
                return ticket["base"]
            if ticket["state"] != "assigned":
                raise LedgerError(f"{id}: cannot record start commit in state {ticket['state']}")
            base = _git(self.repo, "rev-parse", "--verify", f"{ticket['branch']}^{{commit}}")
        with self._write_transaction(immediate=True):
            ticket = self._ticket(id)
            if self._ticket_writer is not None:
                _, stored = cast(tuple[bool, str], self._ticket_decision("pipeline-base", id, True, str(self.repo)))
                if stored:
                    return stored
            else:
                if ticket["base"]:
                    return ticket["base"]
                if ticket["state"] != "assigned":
                    raise LedgerError(f"{id}: cannot record start commit in state {ticket['state']}")
                self._check_publication_mutation(id)
            updated = None
            if self._ticket_source is style_config.ReaderSource.RUST:
                if not self._publishing_selection:
                    updated = self._reservation_change(ticket, self.open_ticket_reservation(ticket), locked=True,
                                                       trees=(base, sorted(self._reservation_commits(ticket, base))))
                reply = self._write_rust_ticket("base", {
                    "id": id, "branch": ticket["branch"], "base": base, "recorded_at": _now(),
                })
                if reply != {"status": "base", "base": base}:
                    raise LedgerError(f"{id}: cargo style ticket base returned a different commit")
            else:
                _ = self._connection.execute("UPDATE tickets SET base=?,updated_at=? WHERE id=?", (base, _now(), id))
            if updated is None:
                self._refresh_reservation(self._ticket(id), self.open_ticket_reservation(ticket))
            else:
                self._save_reservation(id, updated)
            self._check_ticket_pipelines(ticket["unit"])
            return base

    @_ticket_operation("checkpoint")
    def ticket_checkpoint(self, id: str, commit: str, session_dir: str = "", phase: str = "") -> None:
        """Mark the ticket checkpointed; a unit run folder and phase name the reservation record its merge releases."""
        ticket = self._ticket(id)
        reservation = (session_dir, phase)
        # A reference may need resolving, but the stored hash and reservation prove an exact repeat without Git.
        if self._ticket_writer is not None:
            repeat, resolve = cast(tuple[bool, bool], _decision(self._ticket_writer, "checkpoint", {"probe": [id, commit, reservation]}))
        else:
            previous = ticket["checkpoint"] if ticket["state"] == "checkpointed" else commit
            repeat = self._ticket_arrived(ticket, "checkpointed", previous, reservation=reservation) and commit == previous
            resolve = not ticket["checkpoint"] or commit != ticket["checkpoint"]
        if repeat:
            _ = self.open_ticket_reservation(ticket)
            self.check_blocked_needs(ticket)
            return
        if resolve:
            commit = _git(self.repo, "rev-parse", "--verify", f"{commit}^{{commit}}")
        _ = self._ticket_transition(id, "checkpointed", commit, reservation=reservation)

    def _binding_carry(self, writer: style_reader.TicketWriter, ticket: TicketRecord, checkpoint: str) -> BindingCarryForward:
        if not _decision(writer, "checkpoint", {"binding_start": [ticket["base"], ticket["finding_ids"]]}):
            return BindingCarryForward()
        inputs = [(item.path, item.kind, item.before, item.after, item.line, item.text)
                  for item in self.named_held(ticket["finding_ids"])]
        request: dict[str, object] = {"commit": checkpoint, "family": "types", "judgments": []}
        selection = self._ticket_coverage(checkpoint={**request, "bindings": {"paths": {
            "base": ticket["base"], "files": ticket["files"], "edits": inputs}}})
        paths = cast(list[str], selection["paths"])
        if not paths:
            return BindingCarryForward()
        groups = self._rust_binding_renames(ticket, paths, checkpoint)
        edits = [{"path": path, "pairs": [(pair.line, pair.text, pair.old, pair.new) for pair in groups[path]]}
                 for path in paths]
        judgments, sites = json_list(_decision(writer, "checkpoint", {"bindings": paths}))
        policy = Path(approved_renames.__file__).with_name("rename_policy.toml")
        result = self._ticket_coverage(checkpoint={**request, "bindings": {"carry": {
            "base": ticket["base"], "paths": edits, "policy": str(policy), "judgments": judgments, "findings": sites}}})
        carried = cast(list[tuple[int, str, str]], result["carried"])
        rows = cast(list[tuple[str, int, str, str]], result["moves"])
        findings = self._requested_findings(tuple(row[0] for row in rows)) if rows else ()
        moves: list[CarriedTypesFinding] = []
        for finding, (_, line, value, commit) in zip(findings, rows, strict=True):
            self._finding_anchors[finding] = FindingAnchor(commit, finding.path, finding.line)
            moves.append(CarriedTypesFinding(finding, line, value))
        return BindingCarryForward(tuple(CarriedVerdict(key, CellInputScope(scope), digest)
                                         for key, scope, digest in carried), tuple(moves))

    def binding_carry_forward(self, ticket: TicketRecord, checkpoint: str) -> BindingCarryForward:
        """Carry types inputs only when the ticket's whole path change is a proven binding rename."""
        if self._ticket_writer is not None:
            with _rule_request.session(_requirements(self._ticket_writer)):
                return self._binding_carry(self._ticket_writer, ticket, checkpoint)
        if not ticket["base"]:
            return BindingCarryForward()
        renames: dict[str, list[BindingRename]] = {}
        for finding in self.named_held(ticket["finding_ids"]):
            pair = binding_rename(finding.kind, finding.before, finding.after, finding.line, finding.text)
            if isinstance(pair, BindingRename):
                renames.setdefault(finding.path, []).append(pair)
        if not renames:
            return BindingCarryForward()
        base, tip = self._tip(ticket["base"]), self._tip(checkpoint)
        definitions = {rule.rule_id: rule for rule in self._load_rules() if rule.family == "types"}
        if not definitions:
            return BindingCarryForward()
        open_types = tuple(f for f in self.held_findings(AllHeldFindings())
                           if isinstance(f.state, Unfiled | Filed) and base_rule(f.rule) in definitions)
        verdicts: list[CarriedVerdict] = []
        moves: list[CarriedTypesFinding] = []
        for path in ticket["files"]:
            if path not in base.blobs or path not in tip.blobs or base.blobs[path] == tip.blobs[path]:
                continue
            if path not in renames:
                continue
            pairs = self._binding_renames(ticket, path, checkpoint)
            if not pairs:
                continue
            key = (ticket["id"], path, checkpoint)
            if key not in self._binding_proofs:
                before, after = self._file_at(base.commit, path), self._file_at(checkpoint, path)
                if not isinstance(before, bytes) or not isinstance(after, bytes):
                    continue
                source = before.decode(errors="replace")
                proof = binding_rename_check(path, source, after.decode(errors="replace"), pairs)
                self._binding_proofs[key] = binding_admission_check(source, pairs, proof, current=after.decode(errors="replace"))
            proof = self._binding_proofs[key]
            if not proof.explained or not any(isinstance(check, AppliedInCode) for check in proof.checks.values()):
                continue
            rows = cast(list[tuple[int, str, str, str, str, Verdict, str, str, str, str]], self._connection.execute(
                    'SELECT j.id,j.rule,j.rule_blob,j.input_fingerprint,j."commit",j.verdict,j.input_scope,j.declared_scope,j.read_files,j.ticket FROM active_judgments j WHERE j.path=? AND j.id=(SELECT newest.id FROM active_judgments newest '
                    + 'WHERE newest.rule=j.rule AND newest.path=j.path ORDER BY newest.recorded_at DESC,newest.id DESC LIMIT 1) '
                    + 'ORDER BY j.id',
                    (path,),
                ).fetchall())
            blocked: set[str] = set()
            for judgment_id, rule, blob, fingerprint, commit, verdict, scope, declared, reads, holder in rows:
                definition = definitions.get(base_rule(rule))
                if definition is None:
                    continue
                judgment = Judgment(blob, fingerprint, commit, verdict, CellInputScope(scope),
                                    DeclaredInputScope(declared), _read_files(reads), holder)
                judgments = (judgment, *self._judgments(rule, path))
                try:
                    if (not self._is_ancestor(judgment.commit, base.commit)
                            or judgment not in self._rows_after_removals(judgments, base.commit)):
                        blocked.add(rule)
                        continue
                    judged = self._tip(judgment.commit)
                    scope = _comparison_scope(judgment.declared_scope, _cell_scope(definition, path, tip))
                    old_inputs = (_read_inputs(judged, path, judgment.reads) if isinstance(judgment.reads, ReadFiles)
                                  else self._scope_inputs(judged, scope, path))
                    new_inputs = (_read_inputs(tip, path, judgment.reads) if isinstance(judgment.reads, ReadFiles)
                                  else self._scope_inputs(tip, scope, path))
                    other_old = {name: entry for name, entry in old_inputs.items() if name != path}
                    other_new = {name: entry for name, entry in new_inputs.items() if name != path}
                    if (judgment.verdict == "removed" or not rule_catalog.judged_text_unchanged(judgment.rule_blob, definition)
                            or judged.blobs.get(path) != base.blobs[path] or other_old != other_new
                            or not self._judgment_inputs_match(judgment, judged, scope, path, "types")):
                        blocked.add(rule)
                        continue
                    fingerprint = (_read_fingerprint(tip, path, judgment.reads) if isinstance(judgment.reads, ReadFiles)
                                   else self._fingerprint(tip, scope, path))
                except GitReadFailed:
                    raise
                except LedgerError:
                    blocked.add(rule)
                    continue
                verdicts.append(CarriedVerdict(judgment_id, scope, fingerprint))
            after = self._file_at(checkpoint, path)
            if not isinstance(after, bytes):
                continue
            lines = after.decode(errors="replace").splitlines()
            for finding in open_types:
                if finding.path != path or finding.rule in blocked or rule_changed_since_judged(finding, definitions):
                    continue
                anchor = self.finding_anchor(finding)
                read = anchor.commit if isinstance(anchor, FindingAnchor) else ""
                if not read or self._tip(read).blobs.get(path) != base.blobs[path]:
                    continue
                line = proof.line_map.get(finding.line, 0)
                if 1 <= line <= len(lines):
                    moves.append(CarriedTypesFinding(finding, line, lines[line - 1]))
        return BindingCarryForward(tuple(verdicts), tuple(moves))

    def latest_ticket_judgments(self, ticket_id: str) -> tuple[TicketJudgment, ...]:
        if self._ticket_writer is not None:
            rows = cast(list[tuple[int, str, str, str, Verdict, str, str]],
                        _decision(self._ticket_writer, "checkpoint", {"latest": ticket_id}))
        else:
            rows = cast(list[tuple[int, str, str, str, Verdict, str, str]], self._connection.execute(
                'SELECT j.id,j.rule,j.path,j."commit",j.verdict,j.declared_scope,j.read_files FROM active_judgments j WHERE j.ticket=? '
                + 'AND j.id=(SELECT latest.id FROM active_judgments latest WHERE latest.ticket=j.ticket '
                + 'AND latest.rule=j.rule AND latest.path=j.path ORDER BY latest.recorded_at DESC,latest.id DESC LIMIT 1) '
                + 'ORDER BY j.id',
                (ticket_id,),
            ).fetchall())
        return tuple(TicketJudgment(judgment_id, rule, path, commit, verdict, DeclaredInputScope(declared), _read_files(reads))
                     for judgment_id, rule, path, commit, verdict, declared, reads in rows)

    def filed_build_findings(self, ticket_id: str) -> tuple[HeldFinding, ...]:
        """The filed findings this ticket holds for its build."""
        if self._ticket_writer is not None:
            findings = cast(list[HeldFindingRow], _decision(self._ticket_writer, "finding-build", ticket_id))
            return tuple(self._held_from(row) for row in findings)
        rows = cast(list[tuple[str]], self._connection.execute(
            "SELECT finding_id FROM held_findings WHERE build_ticket=? AND state='filed' ORDER BY finding_id", (ticket_id,),
        ).fetchall())
        return tuple(self._held(finding_id) for (finding_id,) in rows)

    def _rust_recheck_merged(self) -> tuple[FindingNotBuilt, ...]:
        writer = self._ticket_writer
        assert writer is not None
        if not _decision(writer, "finding-recheck"):
            return ()
        policy = Path(approved_renames.__file__).with_name("rename_policy.toml")
        reply = self._proof_read("recheck_merged", policy=str(policy))
        effect = json_object(reply["effect"])
        ids = [text(item["identity"]) for item in map(json_object, json_list(effect["recheck"]))]
        failures: list[FindingNotBuilt] = []
        for row in map(json_object, json_list(reply["failures"])):
            cause = style_finding.applied_check(row["cause"])
            if isinstance(cause, AppliedInCode):
                raise LedgerError("the recheck reported an applied finding as a failure")
            failures.append(FindingNotBuilt(text(row["identity"]), cause))
        with self._proof_write():
            revision = self.revision()
            if reply["revision"] != revision or ids != _decision(writer, "finding-recheck"):
                raise ChangedBeforeLock("the merged findings changed before the recheck")
            if ids:
                self._apply_rust_ticket("build-change", {"revision": revision, "recorded_at": _now(), "effect": effect})
        return tuple(failures)

    def recheck_merged_findings(self) -> tuple[FindingNotBuilt, ...]:
        """Check the build evidence for filed findings with merged proposal tickets."""
        if self._ticket_writer is not None:
            with self.git_operation("held recheck-merged"):
                return self._retry(self._rust_recheck_merged)
        with self.git_operation("held recheck-merged"), self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            rows = cast(list[tuple[str, str]], self._connection.execute(
                "SELECT h.finding_id,t.checkpoint FROM held_findings h JOIN tickets t ON t.id=h.build_ticket "
                + "WHERE h.state='filed' AND t.state='merged' AND t.kind='proposal' ORDER BY h.finding_id",
            ).fetchall())
            checks = tuple((finding_id, self._built_check(self._held(finding_id), checkpoint))
                           for finding_id, checkpoint in rows)
            return self._record_build_checks(checks)

    def _history(self, writer: style_reader.TicketWriter, request: dict[str, object]) -> object:
        result = _decision(writer, "history", str(self.repo), request)
        if isinstance(result, dict):
            failure = cast(dict[str, object], result)
            raise GitReadFailed(("git", "-C", str(self.repo), *cast(list[str], failure["git"])),
                                cast(int, failure["status"]), str(failure["stderr"]))
        return result

    def _carry_ids(self, writer: style_reader.TicketWriter, ticket: TicketRecord, checkpoint: str,
                   latest: tuple[TicketJudgment, ...], removals: frozenset[tuple[int, str, str, str, str]]) -> tuple[list[object], bool]:
        judgments = [{"id": row.judgment_id, "rule": row.rule, "path": row.path, "verdict": row.verdict,
                      "commit": row.commit, "declared": row.declared_scope,
                      "reads": row.reads.paths if isinstance(row.reads, ReadFiles) else None} for row in latest]
        return cast(tuple[list[object], bool], self._history(writer, {"carry": {
            "base": ticket["base"], "end": checkpoint, "state": ticket["state"], "kind": ticket["kind"],
            "judgments": judgments, "removals": sorted(removals)}}))

    def checkpoint_restamps(self, ticket: TicketRecord, checkpoint: str) -> CheckpointRestamps | NoRestamps:
        """The verdicts of this ticket that carry across edits made only by this ticket."""
        if self._ticket_writer is not None:
            if not self._history(self._ticket_writer, {"restamp": [ticket["base"], checkpoint]}):
                return NoRestamps()
        elif not ticket["base"] or not self._is_ancestor(ticket["base"], checkpoint):
            return NoRestamps()
        latest = self.latest_ticket_judgments(ticket["id"])
        removals = self._removals(latest)
        if self._ticket_writer is not None:
            inputs, check_branch = self._carry_ids(self._ticket_writer, ticket, checkpoint, latest, removals)
            if not inputs:
                return CheckpointRestamps(latest, removals, ())
            branch = self._style_branch_name() if check_branch else ""
            result = self._ticket_coverage(checkpoint={"commit": checkpoint, "family": ticket["family"],
                                                       "judgments": inputs, "branch": branch})
            rows = cast(list[tuple[int, str, str]], result["carried"])
            proof = _StyleTipRestamps if result["at_style_tip"] is True else CheckpointRestamps
            return proof(latest, removals, tuple(CarriedVerdict(identity, CellInputScope(scope), digest)
                                                 for identity, scope, digest in rows))
        self._catalog = self._load_rules()
        tip = self._tip(checkpoint)
        own_commits = set(_git(self.repo, "rev-list", "--first-parent", checkpoint, "^" + ticket["base"]).splitlines())
        carried: list[CarriedVerdict] = []
        changes: dict[tuple[str, tuple[str, ...]], set[str]] = {}
        for judgment in latest:
            # A removed cell keeps the commit that deleted its file; it has no inputs to carry.
            if judgment.verdict == "removed":
                continue
            try:
                definition = self._component_rule(judgment.rule)
                if definition.family != ticket["family"] or judgment.commit == checkpoint:
                    continue
                if not self._is_ancestor(judgment.commit, checkpoint):
                    continue
                # A removal in the checkpoint by any ticket ends the cell, so a verdict before it does not carry.
                after = self._rows_after_removals(self._judgments(judgment.rule, judgment.path), checkpoint)
                if judgment.commit not in {row.commit for row in after if row.verdict != "removed"}:
                    continue
                paths = (judgment.path, *judgment.reads.paths) if isinstance(judgment.reads, ReadFiles) else (judgment.path,)
                key = judgment.commit, paths
                if key not in changes:
                    changes[key] = set(_git(self.repo, "rev-list", "--full-history", checkpoint,
                                            "^" + judgment.commit, "--", *paths).splitlines())
                if not changes[key] <= own_commits:
                    continue
                scope = _comparison_scope(judgment.declared_scope, _cell_scope(definition, judgment.path, tip))
                fingerprint = (_read_fingerprint(tip, judgment.path, judgment.reads) if isinstance(judgment.reads, ReadFiles)
                               else self._fingerprint(tip, scope, judgment.path))
            except GitReadFailed:
                raise
            except LedgerError:
                continue
            carried.append(CarriedVerdict(judgment.judgment_id, scope, fingerprint))
        return CheckpointRestamps(latest, removals, tuple(carried))

    def _removals(self, judgments: tuple[TicketJudgment, ...]) -> frozenset[tuple[int, str, str, str, str]]:
        """The removed rows of any ticket on the cells of these judgments, as (id, ticket, rule, path, commit).

        A yield deletes rows and SQLite can give a deleted id to the next row, so the id alone does not name a removal.
        """
        cells = {(judgment.rule, judgment.path) for judgment in judgments}
        if self._ticket_writer is not None:
            removed = cast(list[tuple[int, str, str, str, str]],
                           _decision(self._ticket_writer, "checkpoint", {"removals": sorted(cells)}))
            return frozenset((key, owner, rule, path, commit) for key, owner, rule, path, commit in removed)
        rows = cast(list[tuple[int, str, str, str, str]], self._connection.execute(
            'SELECT id,ticket,rule,path,"commit" FROM active_judgments WHERE verdict=\'removed\'').fetchall())
        return frozenset(row for row in rows if (row[2], row[3]) in cells)

    @_ticket_operation("merge")
    def ticket_merge(self, id: str) -> TicketMergeResult:
        """Save holder releases and merge the ticket in one transaction.

        Report holder lookup failures after the merge. Retry only the saved claim IDs.
        A completed merge returns the findings that wait for a person to mark them built.
        """
        if self._ticket_writer is not None:
            pending = cast(list[tuple[str, FindingKind]] | None, _decision(self._ticket_writer, "merge-pending", id))
            if pending is not None:
                return tuple(FindingNotBuilt(identity, NoAppliedCheck(kind)) for identity, kind in pending)
        elif self._ticket_arrived(self._ticket(id), "merged"):
            return tuple(FindingNotBuilt(finding.finding_id, NoAppliedCheck(finding.kind)) for finding in self.filed_build_findings(id))
        return self._ticket_transition(id, "merged")

    @_ticket_operation("restore-checkpoint")
    def ticket_restore_checkpoint(self, id: str) -> None:
        """Restore a checkpoint and its proposal findings cancelled together by rule-body withdrawal.

        The retained checkpoint proves the ticket reached checkpointed before dropped. Immutable finding
        membership and matching transaction timestamps prove the findings were released by that cancellation.
        Rule-body withdrawal rows distinguish withdrawn findings from other reasons for leaving a decision.
        No coverage judgment or rule generation is restored; merge still owns the applied checks.
        """
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            ticket = self._ticket(id)
            self._check_restorable_checkpoint(ticket)
            if self._ticket_writer is None and self._connection.execute("SELECT 1 FROM tickets WHERE unit=? AND state IN ('queued','assigned','checkpointed') LIMIT 1",
                                        (ticket["unit"],)).fetchone():
                raise LedgerError(f"{id}: cannot restore while its unit has open tickets")
            self._check_reservation_overlap(ticket, self.open_ticket_reservation(ticket))
            now = _now()
            if self._ticket_source is style_config.ReaderSource.RUST:
                self._apply_rust_ticket("restore-checkpoint", {"id": id, "revision": self.revision(), "recorded_at": now})
            else:
                _ = self._connection.executemany(
                    "UPDATE held_findings SET state='filed',build_ticket=?,updated_at=? WHERE finding_id=?",
                    [(id, now, finding_id) for finding_id in ticket["finding_ids"]])
                _ = self._connection.execute("UPDATE tickets SET state='checkpointed',updated_at=? WHERE id=?", (now, id))
            self._check_ticket_pipelines(ticket["unit"])
        self.style_counts.changed(staff.StaffId(ticket["unit"]))

    def _check_restorable_checkpoint(self, ticket: TicketRecord) -> None:
        """Check the retained ticket and its rule withdrawal evidence."""
        id = ticket["id"]
        if self._ticket_writer is not None:
            _ = _decision(self._ticket_writer, "restore", id)
            return
        if ticket["state"] != "dropped":
            raise LedgerError(f"{id}: restore requires a dropped ticket")
        if not ticket["checkpoint"]:
            raise LedgerError(f"{id}: no recorded checkpoint to restore")
        if ticket["kind"] != "proposal" or not ticket["finding_ids"]:
            raise LedgerError(f"{id}: restore requires proposal findings")
        decisions = self.ticket_proposals(id)
        withdrawn = False
        for finding_id in ticket["finding_ids"]:
            finding = self._held(finding_id)
            if finding.rule not in ticket["rules"] or finding.path not in ticket["files"]:
                raise LedgerError(f"{finding.finding_id}: not in the ticket's recorded files and rules")
            if (not isinstance(finding.state, Filed | Withdrawn)
                    or isinstance(finding.build_ticket, BuildTicket)):
                raise LedgerError(f"{finding.finding_id}: not released by the ticket's withdrawal")
            if finding.state.proposal not in decisions:
                raise LedgerError(f"{finding.finding_id}: not in the ticket's recorded decisions")
            stamp, judgment, duplicate, gone, built = cast(tuple[str, int, str, str, str], self._connection.execute(
                "SELECT updated_at,withdrawn_by,duplicate_of,declaration_gone_at,built_at FROM held_findings WHERE finding_id=?",
                (finding.finding_id,)).fetchone())
            if stamp != ticket["updated_at"] or judgment or duplicate or gone or built:
                raise LedgerError(f"{finding.finding_id}: withdrawal does not match the ticket's cancellation")
            if isinstance(finding.state, Withdrawn):
                if not isinstance(finding.state.by, RuleBodyChanged):
                    raise LedgerError(f"{finding.finding_id}: no rule-body withdrawal proof")
                withdrawn = True
        if not withdrawn:
            raise LedgerError(f"{id}: no findings prove rule-body withdrawal")

    def _style_branch_name(self) -> str:
        if self._ticket_writer is not None:
            branch = text(_decision(self._ticket_writer, "style-branch"))
        else:
            rows = cast(list[tuple[str]], self._connection.execute("SELECT style_branch FROM sync WHERE id=1").fetchall())
            branch = rows[0][0] if rows else ""
        return branch

    def _style_branch_tip(self) -> tuple[str, str]:
        branch = self._style_branch_name()
        return branch, _git(self.repo, "rev-parse", "--verify", f"{branch}^{{commit}}") if branch else ""

    def pending_publication(self, branch: str) -> PendingPublication | NoPendingPublication:
        row = cast(tuple[str, str, str, str, str, str, str] | None, self._connection.execute(
            "SELECT ticket,branch,parent,candidate,index_paths,session_dir,phase FROM ticket_publications WHERE branch=?",
            (branch,),
        ).fetchone())
        if row is None:
            return NoPendingPublication()
        ticket, branch, parent, commit, paths, session_dir, phase = row
        return PendingPublication(ticket, branch, parent, commit, tuple(cast(list[str], json.loads(paths))),
                                  session_dir, phase)

    def _check_publication_mutation(self, ticket: str) -> None:
        if self._ticket_writer is not None:
            _ = _decision(self._ticket_writer, "reservation-publication", ticket)
            return
        if self._connection.execute("SELECT 1 FROM ticket_publications WHERE ticket=?", (ticket,)).fetchone():
            raise LedgerError(f"{ticket}: publication is pending")

    def _check_checkpoint_cells(self, ticket: str, commit: str) -> None:
        missing = self.unjudged_ticket_cells(ticket, commit, lambda path: not isinstance(_file_blob(self._tip(commit), path), MissingFile))
        if self._ticket_writer is not None:
            _ = _decision(self._ticket_writer, "checkpoint", {"require": [ticket, [(cell.rule, cell.path) for cell in missing]]})
        elif missing:
            raise LedgerError(f"{ticket}: unjudged cells: " + ", ".join(f"{cell.rule} {cell.path}" for cell in missing))

    @_ticket_operation("prepare publication")
    def prepare_publication(self, id: str, publication: PendingPublication, checked: TicketRecord,
                            checked_plan: TicketReservation) -> None:
        """Save the candidate and its complete reservation before the branch moves."""
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            if self._ticket_writer is not None:
                valid = bool(_decision(self._ticket_writer, "publication", id, publication.branch,
                                       self._reservation_json(checked_plan), checked))
                ticket = checked
            else:
                ticket = self._ticket(id)
                self._check_publication_mutation(id)
                self.check_blocked_needs(ticket)
                valid = (ticket == checked and ticket["state"] == "assigned" and ticket["branch"] == publication.branch
                         and self.open_ticket_reservation(ticket) == checked_plan)
            if not valid:
                raise LedgerError(f"{id}: ticket changed during verification; repeat checkpoint")
            self._check_checkpoint_cells(id, publication.commit)
            if self._ticket_writer is not None:
                base, _ = self._checkpoint_base(self._ticket_writer, ticket, checked_plan, publication.commit, True)
            else:
                base = ticket["base"] or checked_plan.base
            actual = self.ticket_changed_paths({**ticket, "base": base}, publication.commit)
            if self._ticket_source is style_config.ReaderSource.RUST:
                updated = self._reservation_change(ticket, checked_plan, locked=True, checkpoint=publication.commit,
                                                   actual=sorted(actual))
                request = self._checkpoint_request(ticket, publication.commit, (publication.session_dir, publication.phase),
                                                   checked_plan, actual, updated)
                request.update(parent=publication.parent, index_paths=json.dumps(publication.paths))
                self._apply_rust_ticket("prepare-publication", request)
                self._check_ticket_pipelines(ticket["unit"])
                return
            self._refresh_reservation({**ticket, "checkpoint": publication.commit}, checked_plan, actual=actual)
            self._check_ticket_pipelines(ticket["unit"])
            _ = self._connection.execute("INSERT INTO ticket_publications VALUES (?,?,?,?,?,?,?)",
                                         (id, publication.branch, publication.parent, publication.commit,
                                          json.dumps(publication.paths), publication.session_dir, publication.phase))

    def finish_publication(self, publication: PendingPublication) -> None:
        """Remove the publication record once the caller releases its reservation."""
        with self._connection:
            if self._ticket_source is style_config.ReaderSource.RUST:
                _ = self._connection.execute("BEGIN IMMEDIATE")
                self._ensure_rust_ticket("finish-publication", {"id": publication.ticket, "candidate": publication.commit})
                return
            _ = self._connection.execute("DELETE FROM ticket_publications WHERE ticket=? AND candidate=?",
                                         (publication.ticket, publication.commit))

    def _ticket_reservation(self, id: str) -> tuple[str, str]:
        """The run folder and phase of the reservation record the ticket's checkpoint kept."""
        if self._ticket_writer is not None:
            run, phase = cast(list[str], _decision(self._ticket_writer, "claim-reference", id))
            return run, phase
        return cast(tuple[str, str], self._connection.execute(
            "SELECT reservation_session_dir,reservation_phase FROM tickets WHERE id=?", (id,)).fetchone())

    @_ticket_operation("release")
    def release_held_reservation(self, id: str) -> HeldReservationRelease | None:
        """Release the berth reservation a final ticket's checkpoint kept; None when it keeps no record to release.

        The style branch tip is the merged commit: a release berth made at a later commit of the unit's branch counts
        when that tip contains it. A confirmed release, or a record that holds no reservation, clears the run folder
        and phase, so a later merge makes no berth call; a release that fails keeps them for the next merge or reconcile.
        """
        if self._ticket_writer is not None:
            reference = cast(tuple[str, str] | None, _decision(self._ticket_writer, "claim-phase", id))
            if reference is None:
                return None
            session_dir, phase = reference
        else:
            rows = cast(list[tuple[str, str, str]], self._connection.execute(
                "SELECT state,reservation_session_dir,reservation_phase FROM tickets WHERE id=?", (id,)).fetchall())
            if not rows:
                raise LedgerError(f"unknown ticket {id}")
            state, session_dir, phase = rows[0]
            if not session_dir:
                return None
            if state not in FINAL_TICKET_STATES:
                raise LedgerError(f"{id}: its reservation is released at ticket merge, not in state {state}")
        scripts = Path(__file__).resolve().parents[1]
        merged = self._style_branch_tip()[1]
        result = subprocess.run([str(scripts / "lib/py"), str(scripts / "direct/phase_reservation.py"), "release-held",
                                 "--session-dir", session_dir, "--phase", phase, "--ticket", id,
                                 "--merged", merged],
                                capture_output=True, text=True, check=False)
        answer = " ".join((result.stdout if result.returncode == 0 else result.stderr).split())
        if result.returncode == 0:
            with self._connection:
                if self._ticket_source is style_config.ReaderSource.RUST:
                    _ = self._connection.execute("BEGIN IMMEDIATE")
                    self._ensure_rust_ticket("release-berth", {"id": id, "session_dir": session_dir, "phase": phase})
                else:
                    _ = self._connection.execute("UPDATE tickets SET reservation_session_dir='',reservation_phase='' WHERE id=?", (id,))
        return HeldReservationRelease(f"ticket {id}: {answer or f'phase_reservation.py exited {result.returncode}'}",
                                      result.returncode != 0)

    @_ticket_operation("record berth claim")
    def record_berth_claim(self, id: str, reservation: str, worktree: Path, *,
                           phase_directory: Path | None = None, owner: staff.StaffId | None = None) -> None:
        """Save the exact claim that the phase acquired."""
        if owner is not None:
            if self._ticket_writer is not None:
                _ = _decision(self._ticket_writer, "claim-owner", id, owner)
            elif self.ticket_get(id)["unit"] != owner:
                raise LedgerError(f"ticket {id} belongs to another unit")
        self._save_phase_claim(id, reservation, worktree, phase_directory, "assigned")

    def _claim_id(self, value: object, source: str | Path) -> str:
        from scripts.direct import phase_reservation

        if self._ticket_writer is None:
            return phase_reservation.berth_claim_id(value, source)
        if not _decision(self._ticket_writer, "claim-id", value if isinstance(value, str) else ""):
            raise phase_reservation.StateRefused(f"{source}: invalid Berth claim ID {value!r}")
        return cast(str, value)

    def _save_phase_claim(self, id: str, reservation: str, worktree: Path, phase_directory: Path | None,
                          expected: TicketState) -> None:
        from scripts.direct import phase_reservation

        _ = self._claim_id(reservation, f"ticket {id}")
        root = worktree.resolve()
        if self._ticket_writer is not None:
            _ = _decision(self._ticket_writer, "claim-repository", id, str(self.git_common_directory(root)),
                          str(self.git_common_directory(self.repo)))
        elif self.git_common_directory(root) != self.git_common_directory(self.repo):
            raise LedgerError(f"ticket {id}: Berth claim needs a worktree in this repository")
        name = (phase_reservation.read_phase_work_name(phase_directory, staff.caller_identity(), root=root)
                if phase_directory is not None else "")
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            ticket = self._ticket(id)
            # This table is optional at schema 52. The Rust readers do not use it.
            self._write_row(
                "berth-claims-table",
                "CREATE TABLE IF NOT EXISTS ticket_berth_claims (reservation TEXT PRIMARY KEY, ticket TEXT "
                + "NOT NULL REFERENCES tickets(id), worktree TEXT NOT NULL, released INTEGER NOT NULL DEFAULT 0 "
                + "CHECK(released IN (0,1)))",
                (),
            )
            self._write_row(
                "berth-claims-index",
                "CREATE INDEX IF NOT EXISTS pending_ticket_berth_claims ON ticket_berth_claims(ticket) WHERE "
                + "released=0",
                (),
            )
            if self._ticket_writer is not None:
                insert = bool(_decision(self._ticket_writer, "claim-save", id, reservation, str(root), expected))
            else:
                previous = cast(tuple[str, str] | None, self._connection.execute(
                    "SELECT ticket,worktree FROM ticket_berth_claims WHERE reservation=?", (reservation,)).fetchone())
                if previous is not None and previous != (id, str(root)):
                    raise LedgerError(f"reservation {reservation} already belongs to ticket {previous[0]} in {previous[1]}")
                if previous is None:
                    if ticket["state"] != expected:
                        raise LedgerError(f"ticket {id}: cannot record a berth claim in state {ticket['state']}")
                insert = previous is None
            if insert:
                self._write_row(
                    "berth-save-claim",
                    "INSERT INTO ticket_berth_claims(reservation,ticket,worktree) VALUES (?,?,?)",
                    (reservation, id, str(root)),
                )
            if phase_directory is not None:
                self._write_row(
                    "berth-work-table",
                    "CREATE TABLE IF NOT EXISTS ticket_berth_claim_work (reservation TEXT PRIMARY KEY REFERENCES "
                    + "ticket_berth_claims(reservation), directory TEXT NOT NULL, work_name TEXT NOT NULL)",
                    (),
                )
                identity = (str(phase_directory), name)
                self._write_row(
                    "berth-save-work",
                    "INSERT OR IGNORE INTO ticket_berth_claim_work VALUES (?,?,?)",
                    (reservation, *identity),
                )
                if self._ticket_writer is not None:
                    _ = _decision(self._ticket_writer, "claim-work", reservation, *identity)
                else:
                    saved = cast(tuple[str, str], self._connection.execute(
                        "SELECT directory,work_name FROM ticket_berth_claim_work WHERE reservation=?", (reservation,)).fetchone())
                    if saved != identity:
                        raise LedgerError(f"reservation {reservation} already belongs to another phase instance")

    def _has_berth_table(self, table: str) -> bool:
        return self._connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone() is not None

    def _remember_assigned_worktree(self, ticket: TicketRecord, branch: str) -> None:
        """Record the holder worktree while the ticket is assigned."""
        output = _git(self.repo, "for-each-ref", "--format=%(refname)%00%(worktreepath)", branch)
        refs = [(ref, path) for ref, _, path in (line.partition("\0") for line in output.splitlines())]
        writer = self._ticket_writer
        worktree = (cast(str | None, _decision(writer, "claim-branch", branch, refs)) if writer is not None else
                    next((path for ref, path in refs if ref == branch and path), None))
        if worktree:
            self._save_ticket_berth_worktree(ticket["id"], Path(worktree).resolve())
            return
        row = self.unit_row(ticket["unit"]).worktree
        if writer is not None:
            selected = str(_decision(writer, "claim-staff-tree", False,
                                     str(row.path) if isinstance(row, staff.PresentWorktree) else "",
                                     str(row.path) if isinstance(row, staff.RemovedWorktree) else ""))
            if selected:
                self._save_ticket_berth_worktree(ticket["id"], Path(selected).resolve())
        elif isinstance(row, staff.PresentWorktree):
            self._save_ticket_berth_worktree(ticket["id"], row.path.resolve())

    def _save_ticket_berth_worktree(self, ticket: str, worktree: Path) -> None:
        # These tables are optional at schema 52. The Rust readers do not use them.
        self._write_row(
            "berth-worktrees-table",
            "CREATE TABLE IF NOT EXISTS ticket_berth_worktrees (ticket TEXT PRIMARY KEY REFERENCES "
            + "tickets(id), worktree TEXT NOT NULL)",
            (),
        )
        self._write_row(
            "berth-save-worktree",
            "INSERT INTO ticket_berth_worktrees VALUES (?,?) ON CONFLICT(ticket) DO NOTHING",
            (ticket, str(worktree)),
        )

    def _legacy_berth_worktree(self, unit: str) -> Path | None:
        """Get the worktree from the staff record for a ticket that predates worktree recording."""
        from scripts.direct import phase_reservation

        row = ticket_holder(unit, staff.snapshot()).worktree
        if self._ticket_writer is not None:
            selected = str(_decision(self._ticket_writer, "claim-staff-tree", True,
                                     str(row.path) if isinstance(row, staff.PresentWorktree) else "",
                                     str(row.path) if isinstance(row, staff.RemovedWorktree) else ""))
            return phase_reservation.holder_path(Path(selected)) if selected else None
        return phase_reservation.holder_path(row.path) if isinstance(row, staff.PresentWorktree | staff.RemovedWorktree) else None

    def _holder_has_live_ticket(self, id: str, unit: str, worktree: Path) -> bool:
        from scripts.direct import phase_reservation

        if self._ticket_writer is not None:
            rows = cast(list[tuple[str, str | None]], _decision(self._ticket_writer, "claim-live", id))
        else:
            if self._has_berth_table("ticket_berth_worktrees"):
                join = "LEFT JOIN ticket_berth_worktrees w ON w.ticket=t.id "
                column = "w.worktree"
            else:
                join = ""
                column = "NULL"
            rows = cast(list[tuple[str, str | None]], self._connection.execute(
                f"SELECT DISTINCT t.unit,{column} FROM tickets t {join}"
                + "WHERE t.id<>? AND t.state IN ('assigned','checkpointed')", (id,)).fetchall())
        writer = self._ticket_writer
        for owner, path in rows:
            if writer is not None:
                source = _decision(writer, "claim-release-peer", unit, owner, path)
                if source == "live":
                    return True
                try:
                    checkout = (self._legacy_berth_worktree(owner) if source == "legacy" else
                                phase_reservation.holder_path(Path(cast(str, path))))
                    if _decision(writer, "claim-release-match", str(checkout) if checkout is not None else None, str(worktree)):
                        return True
                except (OSError, ValueError, TypeError, RuntimeError, staff.StaffRefused) as error:
                    raise _HolderReleaseCheckRefused(f"peer {owner}: {error}") from error
                continue
            if path is None and owner == unit:
                return True
            try:
                checkout = phase_reservation.holder_path(Path(path)) if path is not None else self._legacy_berth_worktree(owner)
                if checkout is None:
                    raise LedgerError("the live ticket has no recorded holder worktree")
            except (OSError, ValueError, TypeError, RuntimeError, staff.StaffRefused) as error:
                raise _HolderReleaseCheckRefused(f"peer {owner}: {error}") from error
            if checkout == worktree:
                return True
        return False

    def _holder_release_exclusions(self, unit: str, worktree: Path, candidates: set[str]) -> set[str]:
        """Read the claims that only a phase may release."""
        from scripts.direct import phase_reservation

        try:
            checked: set[Path] = set()
            writer = self._ticket_writer
            if self._ticket_writer is not None:
                rows = cast(list[tuple[str, str, str, int]], _decision(self._ticket_writer, "claim-exclusions"))
            else:
                rows = cast(list[tuple[str, str, str, int]], self._connection.execute(
                    "SELECT ticket,session_dir,phase,max(publishing) FROM ("
                    + "SELECT id AS ticket,reservation_session_dir AS session_dir,reservation_phase AS phase,0 AS publishing "
                    + "FROM tickets WHERE reservation_session_dir!='' OR reservation_phase!='' "
                    + "UNION ALL SELECT ticket,session_dir,phase,1 FROM ticket_publications WHERE session_dir!='' OR phase!=''"
                    + ") GROUP BY ticket,session_dir,phase").fetchall())
            named: set[str] = set()
            for ticket, session, phase, publishing in rows:
                try:
                    if writer is not None:
                        _ = _decision(writer, "claim-release-reference", session, phase_reservation.phase_directory_name(phase))
                    elif not Path(session).is_absolute() or not phase_reservation.phase_directory_name(phase):
                        raise LedgerError("the phase reference needs a run path and a phase")
                    directory = phase_reservation.phase_directory(Path(session).resolve(strict=True), phase)
                    claim = phase_reservation.saved_ticket_claim(directory, ticket, publishing=bool(publishing))
                    if claim:
                        named.add(self._claim_id(claim, directory / phase_reservation.STATE_FILE))
                except (OSError, ValueError) as error:
                    raise _HolderReleaseCheckRefused(f"ticket {ticket}: {error}") from error
                checked.add(directory)
            holders = phase_reservation.phase_claim_holders(self.repo, checked, unit, self._reported_missing_holders)
            if self._ticket_writer is not None or self._has_berth_table("ticket_berth_claims"):
                if self._ticket_writer is not None:
                    exact = cast(list[tuple[object, str, str | None]], _decision(self._ticket_writer, "claim-exact"))
                else:
                    exact = cast(list[tuple[object, str, str | None]], self._connection.execute(
                        "SELECT c.reservation,c.worktree,t.state FROM ticket_berth_claims c LEFT JOIN tickets t ON t.id=c.ticket "
                        + "WHERE c.released=0 OR t.state IS NULL OR t.state NOT IN ('merged','dropped')").fetchall())
                for value, path, state in exact:
                    if isinstance(value, list):
                        value = bytes(cast(list[int], value))
                    reservation = self._claim_id(value, "saved ticket claim")
                    if writer is not None:
                        _ = _decision(writer, "claim-release-ticket", reservation, state)
                    elif state is None:
                        raise LedgerError(f"saved Berth claim {reservation} has no ticket")
                    checkout = phase_reservation.holder_path(Path(path))
                    if writer is not None:
                        previous = holders.get(reservation)
                        _ = _decision(writer, "claim-release-exact", reservation, str(checkout),
                                      str(previous) if previous is not None else None)
                        holders[reservation] = checkout
                    elif holders.setdefault(reservation, checkout) != checkout:
                        raise LedgerError(f"the saved claim and phase record disagree about the holder of {reservation}")
            if writer is not None:
                return set(cast(list[str], _decision(writer, "claim-release-exclusions", str(worktree), list(candidates),
                                                     {key: str(path) for key, path in holders.items()}, list(named))))
            for reservation in candidates:
                if holders.get(reservation, worktree) != worktree:
                    raise LedgerError(f"the holder release and phase or ticket record disagree about the holder of {reservation}")
        except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error, staff.StaffRefused) as error:
            raise _HolderReleaseCheckRefused(str(error)) from error
        return named | holders.keys()

    def _capture_holder_releases(self, ticket: TicketRecord) -> HeldReservationRelease | None:
        """Save idle holder claims before the merge transaction commits."""
        from scripts.direct import phase_reservation

        id, unit = ticket["id"], ticket["unit"]
        try:
            session, phase = self._ticket_reservation(id)
            if session:
                directory = phase_reservation.phase_directory(Path(session), phase)
                _ = phase_reservation.saved_ticket_claim(directory, id)
        except (OSError, ValueError) as error:
            return HeldReservationRelease(f"ticket {id}: berth holder release stays pending: {error}", True)
        try:
            journal = self.git_common_directory(self.repo) / phase_reservation.LEDGER_DIRECTORY / phase_reservation.JOURNAL_FILE
            try:
                _ = journal.stat()
            except FileNotFoundError:
                return None
            if self._ticket_writer is not None:
                saved = cast(str | None, _decision(self._ticket_writer, "claim-holder", id))
            else:
                row: tuple[str] | None = None
                if self._has_berth_table("ticket_berth_worktrees"):
                    row = cast(tuple[str] | None, self._connection.execute(
                        "SELECT worktree FROM ticket_berth_worktrees WHERE ticket=?", (id,)).fetchone())
                saved = row[0] if row else None
            worktree = Path(saved) if saved is not None else self._legacy_berth_worktree(unit)
            if worktree is None:
                raise LedgerError("the ticket has no recorded holder worktree")
            worktree = phase_reservation.holder_path(worktree)
            writer = self._ticket_writer
            if writer is not None:
                _ = _decision(writer, "claim-release-root", str(worktree), str(self.git_common_directory(worktree)),
                              str(self.git_common_directory(self.repo)))
            elif self.git_common_directory(worktree) != self.git_common_directory(self.repo):
                raise LedgerError(f"{worktree}: the holder changed repositories")
            peer_error = None
            try:
                if self._holder_has_live_ticket(id, unit, worktree):
                    return None
            except _HolderReleaseCheckRefused as error:
                peer_error = error
            board = berth_board.read_board(self.repo)
            if isinstance(board, berth_board.BoardUnavailable):
                raise LedgerError(board.reason)
            claims: list[str] = []
            if writer is not None:
                entries = board.reservations() if board.configured else ()
                actions = cast(list[str], _decision(writer, "claim-release-board", board.configured,
                                                    [(entry.reservation_id, entry.lifecycle) for entry in entries]))
                resolved: list[tuple[str, str | None]] = []
                for entry, action in zip(entries, actions, strict=True):
                    reservation = entry.reservation_id
                    if action == "invalid":
                        raise phase_reservation.StateRefused(f"Berth board: invalid Berth claim ID {reservation!r}")
                    if action == "resolve":
                        holder = phase_reservation.existing_holder(
                            entry.holder_worktree_root, f"Berth claim {reservation}", self._reported_missing_holders)
                        resolved.append((reservation, str(holder) if holder is not None else None))
                claims = cast(list[str], _decision(writer, "claim-release-group", str(worktree), resolved))
            else:
                if not board.configured:
                    raise LedgerError("the Berth journal exists but the repository is unconfigured")
                for claim in board.reservations():
                    reservation = self._claim_id(claim.reservation_id, "Berth board")
                    if claim.lifecycle not in ("active", "outstanding"):
                        continue
                    holder = phase_reservation.existing_holder(
                        claim.holder_worktree_root, f"Berth claim {reservation}", self._reported_missing_holders)
                    if holder == worktree:
                        claims.append(reservation)
            if not claims:
                return None
            try:
                if peer_error is not None:
                    raise peer_error
                excluded = self._holder_release_exclusions(unit, worktree, set(claims))
            except _HolderReleaseCheckRefused:
                self._save_holder_releases(id, worktree, claims)
                raise
            claims = (cast(list[str], _decision(writer, "claim-release-save", claims, list(excluded)))
                      if writer is not None else [claim for claim in claims if claim not in excluded])
            if claims:
                self._save_holder_releases(id, worktree, claims)
            return None
        except (OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError, staff.StaffRefused) as error:
            raise _HolderReleaseCheckRefused(str(error)) from error

    def _save_holder_releases(self, id: str, worktree: Path, claims: list[str]) -> None:
        self._save_ticket_berth_worktree(id, worktree)
        self._write_row(
            "berth-releases-table",
            "CREATE TABLE IF NOT EXISTS ticket_berth_releases (reservation TEXT PRIMARY KEY, ticket TEXT "
            + "NOT NULL REFERENCES tickets(id), worktree TEXT NOT NULL)",
            (),
        )
        for reservation in claims:
            self._write_row(
                "berth-save-release",
                "INSERT OR IGNORE INTO ticket_berth_releases VALUES (?,?,?)",
                (reservation, id, str(worktree)),
            )

    def release_merged_reservations(self, id: str = "") -> tuple[HeldReservationRelease, ...]:
        """Release saved phase and holder claims. Keep failures for retry."""
        try:
            return self._release_saved_berth_claims(id)
        except sqlite3.Error as error:
            return (HeldReservationRelease(f"berth claims stay pending: {error}", True),)

    def _holder_claim_ids(self, worktree: str) -> list[str]:
        rows = cast(list[tuple[str]], self._connection.execute(
            "SELECT reservation FROM ticket_berth_releases WHERE worktree=?", (worktree,)).fetchall())
        return [row[0] for row in rows]

    def _release_saved_berth_claims(self, id: str) -> tuple[HeldReservationRelease, ...]:
        from scripts.direct import phase_reservation

        releases: list[HeldReservationRelease] = []
        writer = self._ticket_writer
        if self._ticket_writer is not None or self._has_berth_table("ticket_berth_claims"):
            if self._ticket_writer is not None:
                rows = cast(list[tuple[str, str, str, str, str, str, str]], _decision(self._ticket_writer, "claim-merged", id))
            else:
                has_work = self._has_berth_table("ticket_berth_claim_work")
                rows = cast(list[tuple[str, str, str, str, str, str, str]], self._connection.execute(
                    "SELECT c.ticket,c.reservation,c.worktree,t.reservation_session_dir,t.reservation_phase,"
                    + ("COALESCE(w.directory,''),COALESCE(w.work_name,'') " if has_work else "'','' ")
                    + "FROM ticket_berth_claims c JOIN tickets t ON t.id=c.ticket "
                    + ("LEFT JOIN ticket_berth_claim_work w ON w.reservation=c.reservation " if has_work else "")
                    + "WHERE t.state='merged' AND c.released=0 AND (?='' OR c.ticket=?) ORDER BY c.ticket,c.reservation",
                    (id, id)).fetchall())
            for ticket, reservation, worktree, session, phase, saved_directory, name in rows:
                directory = Path(saved_directory) if saved_directory else None
                check_phase = (bool(_decision(writer, "claim-release-folder", saved_directory, session))
                               if writer is not None else directory is None and bool(session))
                if check_phase:
                    checkpoint = phase_reservation.phase_directory(Path(session), phase)
                    if phase_reservation.holds_ticket_claim(checkpoint, ticket, reservation):
                        directory = checkpoint
                        try:
                            name = phase_reservation.read_phase_work_name(
                                directory, staff.caller_identity(), root=Path(worktree))
                        except (OSError, ValueError) as error:
                            releases.append(HeldReservationRelease(f"ticket {ticket}: reservation {reservation} stays held: {error}", True))
                            continue
                release = self._release_berth_claim(f"ticket {ticket}", reservation, Path(worktree), name)
                if (not release.still_held if writer is None else
                        _decision(writer, "claim-release-confirmed", release.still_held) == "finish"):
                    try:
                        cleared = (directory is not None and phase_reservation.clear(
                            directory, repo=Path(worktree), ticket_claim=(ticket, reservation)))
                    except (OSError, ValueError, RecursionError) as error:
                        release = HeldReservationRelease(f"{release.line}; could not clear the phase record: {error}", True)
                    else:
                        with self._connection:
                            self._write_row(
                                "berth-release-claim",
                                "UPDATE ticket_berth_claims SET released=1 WHERE reservation=?",
                                (reservation,),
                            )
                            if writer is not None:
                                checkpoint_path = phase_reservation.phase_directory(Path(session), phase) if cleared and session else None
                                clear = bool(_decision(writer, "claim-release-clear", cleared, str(directory),
                                                       str(checkpoint_path) if checkpoint_path is not None else ""))
                            else:
                                clear = bool(cleared and session and directory == phase_reservation.phase_directory(Path(session), phase))
                            if clear:
                                self._write_row(
                                    "berth-clear-phase",
                                    "UPDATE tickets SET reservation_session_dir='',reservation_phase='' WHERE id=? AND "
                                    + "reservation_session_dir=? AND reservation_phase=?",
                                    (ticket, session, phase),
                                )
                releases.append(release)

        if self._ticket_writer is not None:
            saved = cast(list[tuple[str]], _decision(self._ticket_writer, "claim-sessions", id))
        else:
            saved = cast(list[tuple[str]], self._connection.execute(
                "SELECT id FROM tickets WHERE state='merged' AND reservation_session_dir!='' "
                + "AND (?='' OR id=?) ORDER BY id", (id, id)).fetchall())
        for (ticket,) in saved:
            try:
                release = self.release_held_reservation(ticket)
            except (OSError, subprocess.SubprocessError, ValueError) as error:
                release = HeldReservationRelease(f"ticket {ticket}: phase release stays pending: {error}", True)
            if release is not None:
                releases.append(release)
        if self._ticket_writer is not None or self._has_berth_table("ticket_berth_releases"):
            if self._ticket_writer is not None:
                holders = cast(list[tuple[str, str, str, str]], _decision(self._ticket_writer, "claim-holders", id))
            else:
                holders = cast(list[tuple[str, str, str, str]], self._connection.execute(
                    "SELECT r.ticket,r.reservation,r.worktree,t.unit FROM ticket_berth_releases r "
                    + "JOIN tickets t ON t.id=r.ticket WHERE t.state='merged' AND (?='' OR r.ticket=?) "
                    + "ORDER BY r.ticket,r.reservation", (id, id)).fetchall())
            for ticket, reservation, worktree, unit in holders:
                with self._connection:
                    # Keep assignment from changing the result until Berth answers.
                    _ = self._connection.execute("BEGIN IMMEDIATE")
                    values: list[str] = []
                    if self._ticket_writer is not None:
                        selected = cast(tuple[str, str, list[str]] | None,
                                        _decision(self._ticket_writer, "claim-current", reservation, ticket))
                        if selected is None:
                            continue
                        current = (selected[0], selected[1])
                        values = selected[2]
                    else:
                        current = cast(tuple[str, str] | None, self._connection.execute(
                            "SELECT r.worktree,t.unit FROM ticket_berth_releases r JOIN tickets t ON t.id=r.ticket "
                            + "WHERE r.reservation=? AND r.ticket=? AND t.state='merged'", (reservation, ticket)).fetchone())
                    if current is None:
                        continue
                    try:
                        if writer is not None:
                            _ = _decision(writer, "claim-release-current", current, (worktree, unit))
                        elif current != (worktree, unit):
                            raise LedgerError("the saved holder changed during the release check")
                        holder = Path(worktree)
                        if writer is not None:
                            _ = _decision(writer, "claim-release-path", str(holder), str(phase_reservation.holder_path(holder)))
                        elif phase_reservation.holder_path(holder) != holder:
                            raise LedgerError(f"{worktree}: the saved holder path changed")
                        if self._ticket_writer is None:
                            values = self._holder_claim_ids(worktree)
                        candidates = {self._claim_id(value, "saved holder claim") for value in values}
                        live = self._holder_has_live_ticket(ticket, unit, holder)
                        if writer is not None:
                            excluded = set[str]() if live else self._holder_release_exclusions(unit, holder, candidates)
                            action = _decision(writer, "claim-release-next", live, reservation, list(excluded))
                            needed = action != "release"
                            live = action == "retain"
                        else:
                            needed = live or reservation in self._holder_release_exclusions(unit, holder, candidates)
                    except _HolderReleaseCheckRefused as error:
                        pending = HeldReservationRelease(f"ticket {ticket}: holder releases stay pending: {error}",
                                                         True, holder_claim=True)
                        if pending not in releases:
                            releases.append(pending)
                        continue
                    except (OSError, ValueError, TypeError, RuntimeError, staff.StaffRefused) as error:
                        releases.append(HeldReservationRelease(f"ticket {ticket}: berth holder release stays pending: {error}",
                                                               True, holder_claim=True))
                        continue
                    if needed:
                        self._write_row(
                            "berth-finish-release",
                            "DELETE FROM ticket_berth_releases WHERE reservation=?",
                            (reservation,),
                        )
                        if not live:
                            releases.append(HeldReservationRelease(
                                f"ticket {ticket}: only a phase can release reservation {reservation}", False, holder_claim=True))
                        continue
                    release = self._release_berth_claim(f"ticket {ticket}, holder {worktree}", reservation, Path(worktree))
                    if (not release.still_held if writer is None else
                        _decision(writer, "claim-release-confirmed", release.still_held) == "finish"):
                        self._write_row(
                            "berth-finish-release",
                            "DELETE FROM ticket_berth_releases WHERE reservation=?",
                            (reservation,),
                        )
                    releases.append(replace(release, holder_claim=True))
        return tuple(releases)

    def retry_merged_berth_releases(self) -> tuple[str, ...]:
        """Retry saved releases and return the reports for claims still held."""
        return tuple(release.line for release in self.release_merged_reservations() if release.still_held)

    def _release_berth_claim(self, holder: str, value: object, worktree: Path,
                             name: str = "", *, keep_work: bool = False) -> HeldReservationRelease:
        from scripts.direct import phase_reservation

        try:
            reservation = self._claim_id(value, holder)
        except phase_reservation.StateRefused as error:
            return HeldReservationRelease(f"{error}; release stays pending", True)
        prefix = f"{holder}: reservation {reservation}"
        try:
            if self._ticket_writer is not None:
                common = str(self.git_common_directory(worktree)) if worktree.is_absolute() else ""
                valid = bool(_decision(self._ticket_writer, "claim-release-worktree", str(worktree), common,
                                       str(self.git_common_directory(self.repo)) if common else ""))
            else:
                valid = worktree.is_absolute() and self.git_common_directory(worktree) == self.git_common_directory(self.repo)
            if not valid:
                return HeldReservationRelease(f"{prefix} stays held: invalid holder worktree {worktree}", True)
            status = phase_reservation.release_claim(worktree, reservation, name, keep_work=keep_work)
            return HeldReservationRelease(f"{prefix}: {status}", False)
        except (OSError, subprocess.TimeoutExpired, ValueError, GitReadFailed) as error:
            reason = str(error)
        state = phase_reservation.lifecycle(self.repo, reservation)
        if (bool(_decision(self._ticket_writer, "claim-release-retry", state)) if self._ticket_writer is not None else
                state in ("released_after_checkpoint", "released_without_checkpoint", "integration_verified_without_checkpoint")):
            return HeldReservationRelease(f"{prefix}: already released", False)
        return HeldReservationRelease(f"{prefix} stays held: {reason}", True)

    def wait_for_sync(self, unit: str) -> None:
        unit = str(self.unit_row(unit).id)
        with self._write_transaction():
            self._write_row(
                "wait-sync", "INSERT INTO sync_waits VALUES (?,?,?) ON CONFLICT(unit) DO NOTHING", (unit, _now(), uuid.uuid4().hex),
            )

    def clear_sync_wait(self, unit: str) -> None:
        unit = str(self.unit_row(unit).id)
        with self._write_transaction():
            self._write_row("clear-sync", "DELETE FROM sync_waits WHERE unit=?", (unit,))

    def acknowledge_sync_wait(self, wait: SyncWait) -> None:
        with self._connection:
            self._write_row(
                "ack-sync", "DELETE FROM sync_waits WHERE unit=? AND token=?", (wait.unit, wait.token),
            )

    def sync_waits(self) -> tuple[SyncWait, ...]:
        if self._ticket_source is style_config.ReaderSource.RUST:
            waits = cast(list[tuple[str, str, str]], self._shared_read("waits"))
            return tuple(SyncWait(*wait) for wait in waits)
        rows = cast(list[tuple[str, str, str]], self._connection.execute(
            "SELECT unit,since,token FROM sync_waits ORDER BY since,unit",
        ).fetchall())
        return tuple(SyncWait(unit, since, token) for unit, since, token in rows)

    def ticket_origin(self, id: str) -> ApprovedProposal | SelectedByCoverage:
        if self._ticket_source is style_config.ReaderSource.RUST:
            origin = cast(dict[str, object], self._shared_read({"origin": id}))
            if "coverage" in origin:
                return SelectedByCoverage(str(origin["coverage"]))
            return ApprovedProposal(Path(str(origin["proposal"])), str(origin["unit"]),
                                    tuple(cast(list[str], json.loads(str(origin["findings"])))),
                                    tuple(cast(list[str], origin["paths"])), str(origin["base"]),
                                    tuple(map(Path, cast(list[str], origin["others"]))))
        ticket = self._ticket(id)
        if ticket["kind"] != "proposal":
            return SelectedByCoverage(ticket["base"])
        return ApprovedProposal(Path(ticket["proposal"]), ticket["unit"], tuple(ticket["finding_ids"]),
                                tuple(widened["path"] for widened in ticket["widened"]), ticket["base"],
                                tuple(issue for issue in self.ticket_proposals(id) if str(issue) != ticket["proposal"]))

    def ticket_crate(self, id: str) -> str:
        """The crate whose work the ticket builds or judges."""
        return self._ticket(id)["crate"]

    def ticket_proposals(self, id: str) -> tuple[Path, ...]:
        """Every decision a ticket builds, including the primary decision of a legacy ticket."""
        if self._ticket_source is style_config.ReaderSource.RUST:
            return tuple(map(Path, cast(list[str], self._shared_read({"issues": id}))))
        rows = cast(list[tuple[str]], self._connection.execute(
            "SELECT proposal FROM ticket_proposals WHERE ticket=? ORDER BY proposal", (id,),
        ).fetchall())
        if rows:
            return tuple(Path(row[0]) for row in rows)
        proposal = self._ticket(id)["proposal"]
        return (Path(proposal),) if proposal else ()

    def proposal_tickets(self) -> tuple[TicketRecord, ...]:
        if self._ticket_source is style_config.ReaderSource.RUST:
            return self._ticket_list("proposals")
        rows = cast(list[tuple[str]], self._connection.execute(
            "SELECT id FROM tickets WHERE kind='proposal' ORDER BY created_at,id",
        ).fetchall())
        return tuple(self._ticket(row[0]) for row in rows)

    def merged_proposal_ticket_ids(self, issue: Path) -> tuple[str, ...]:
        """Read the merged tickets that build this issue."""
        if self._ticket_source is style_config.ReaderSource.RUST:
            return tuple(cast(list[str], self._shared_read({"merged": str(issue)})))
        rows = cast(list[tuple[str, str]], self._connection.execute(
            "SELECT t.id,coalesce(p.proposal,t.proposal) "
            + "FROM tickets t LEFT JOIN ticket_proposals p ON p.ticket=t.id "
            + "WHERE t.kind='proposal' AND t.state='merged' ORDER BY t.id",
        ).fetchall())
        return tuple(dict.fromkeys(ticket for ticket, proposal in rows if proposal and Path(proposal) == issue))

    def unsynced_merges(self, proposal: Path) -> tuple[TicketRecord, ...]:
        """The merged tickets of the proposal whose checkpoint the synced commit does not hold."""
        if self._ticket_writer is not None:
            commit, candidates = cast(tuple[str, list[tuple[str, str]]],
                                      _decision(self._ticket_writer, "handoff", {"proposal": str(proposal)}))
            evidence = [(id, checkpoint, self._is_ancestor(checkpoint, commit)) for id, checkpoint in candidates]
            if not evidence:
                return ()
            ids = cast(list[str], _decision(self._ticket_writer, "handoff", {"unsynced": evidence}))
            return tuple(self._ticket(id) for id in ids)
        commit = self.synced_commit()
        return tuple(ticket for ticket in self.proposal_tickets()
                     if ticket["state"] == "merged" and proposal in self.ticket_proposals(ticket["id"])
                     and not self._is_ancestor(ticket["checkpoint"], commit))

    @_ticket_operation("drop")
    def ticket_drop(self, id: str, *, queued_only: bool = False) -> None:
        _ = self._ticket_transition(id, "dropped", required_state="queued" if queued_only else _ANY_ALLOWED_TICKET_STATE)

    @_ticket_operation("recover")
    def ticket_drop_batch(self, id: str, owner: BatchOwner) -> None:
        """Release only this intent's claim, rechecking ownership under the transition write lock."""
        if self._ticket_writer is not None:
            if not self._ticket_decision("pipeline-batch", id, owner.batch):
                return
        else:
            exists = cast(list[tuple[str]], self._connection.execute("SELECT id FROM tickets WHERE id=?", (id,)).fetchall())
            if not exists:
                return
            actual = self.ticket_batch_owner(id)
            if actual != owner:
                raise TicketBatchMismatch(id, actual)
            if self._ticket(id)["state"] == "merged":
                return
        _ = self._ticket_transition(id, "dropped", required_owner=owner)

    def open_tickets(self, *, include_queued: bool = False) -> tuple[TicketRecord, ...]:
        """Read all assigned and checkpointed tickets without requiring an owner filter."""
        if self._ticket_source is style_config.ReaderSource.RUST:
            return self._ticket_list({"open": {"include_queued": include_queued}})
        rows = cast(list[tuple[str]], self._connection.execute(
            "SELECT id FROM tickets WHERE state IN ('assigned','checkpointed') OR (? AND state='queued') "
            + "ORDER BY created_at,id", (include_queued,),
        ).fetchall())
        return tuple(self._ticket(row[0]) for row in rows)

    def ticket_open(self, unit: str) -> tuple[TicketRecord, ...]:
        unit = str(self.unit_row(unit).id)
        if self._ticket_source is style_config.ReaderSource.RUST:
            return self._ticket_list({"unit_open": unit})
        rows = cast(list[tuple[str]], self._connection.execute(
            "SELECT id FROM tickets WHERE unit=? AND state IN ('assigned','checkpointed') ORDER BY created_at,id", (unit,),
        ).fetchall())
        return tuple(self._ticket(row[0]) for row in rows)

    def assigned_ticket_ids(self, unit: str) -> tuple[str, ...]:
        """Read the assigned tickets in phase order."""
        unit = str(self.unit_row(unit).id)
        if self._ticket_source is style_config.ReaderSource.RUST:
            return tuple(cast(list[str], self._shared_read({"assigned": unit})))
        rows = cast(list[tuple[str]], self._connection.execute(
            "SELECT id FROM tickets WHERE unit=? AND state='assigned' ORDER BY created_at,id", (unit,),
        ).fetchall())
        return tuple(ticket for (ticket,) in rows)

    def open_ticket_files(self, unit: str) -> frozenset[str]:
        """Read the files of assigned and checkpointed tickets."""
        unit = str(self.unit_row(unit).id)
        if self._ticket_source is style_config.ReaderSource.RUST:
            return frozenset(cast(list[str], self._shared_read({"files": unit})))
        rows = cast(list[tuple[str]], self._connection.execute(
            "SELECT files FROM tickets WHERE unit=? AND state IN ('assigned','checkpointed')", (unit,),
        ).fetchall())
        return frozenset(path for (files,) in rows for path in cast(list[str], json.loads(files)))

    def _write_handoff(self, change: dict[str, object]) -> None:
        if not self._connection.in_transaction:
            _ = self._connection.execute("BEGIN IMMEDIATE")
        self._apply_rust_ticket("handoff", {"revision": self.revision(), "recorded_at": _now(), "change": change})

    def _merge_handoff(self, checkpoint: str, commit: str) -> None:
        if self._ticket_source is style_config.ReaderSource.RUST:
            self._write_handoff({"merge": (checkpoint, commit)})
        else:
            _ = self._connection.execute("UPDATE handoffs SET state='merged',merge_commit=?,updated_at=? WHERE checkpoint=?",
                                         (commit, _now(), checkpoint))

    def handoff_add(self, checkpoint: str) -> None:
        checkpoint = _git(self.repo, "rev-parse", "--verify", f"{checkpoint}^{{commit}}")
        with self._connection:
            if self._ticket_source is style_config.ReaderSource.RUST:
                self._write_handoff({"add": checkpoint})
                return
            now = _now()
            _ = self._connection.execute("INSERT INTO handoffs VALUES (?,'pending','','',?,?) ON CONFLICT(checkpoint) DO NOTHING", (checkpoint, now, now))

    def handoff_send(self, checkpoint: str, to: str) -> None:
        checkpoint = _git(self.repo, "rev-parse", "--verify", f"{checkpoint}^{{commit}}")
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            if self._ticket_writer is not None:
                change = {"send": (checkpoint, to)}
                if _decision(self._ticket_writer, "handoff", change):
                    self._write_handoff({"send": (checkpoint, to)})
                return
            rows = cast(list[tuple[str, str]], self._connection.execute("SELECT state,sent_to FROM handoffs WHERE checkpoint=?", (checkpoint,)).fetchall())
            if not rows:
                raise LedgerError(f"unknown hand-off {checkpoint}")
            state, sent_to = rows[0]
            if state == "sent" and sent_to == to:
                return
            if state != "pending":
                raise LedgerError(f"{checkpoint}: cannot send hand-off in state {state}")
            if not to:
                raise LedgerError("hand-off send requires --to")
            _ = self._connection.execute("UPDATE handoffs SET state='sent',sent_to=?,updated_at=? WHERE checkpoint=?", (to, _now(), checkpoint))

    def handoff_reroute(self, checkpoint: str, to: str) -> None:
        checkpoint = _git(self.repo, "rev-parse", "--verify", f"{checkpoint}^{{commit}}")
        if self._ticket_writer is None and not to:
            raise LedgerError("hand-off reroute requires --to")
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            if self._ticket_writer is not None:
                change = {"reroute": (checkpoint, to)}
                if _decision(self._ticket_writer, "handoff", change):
                    self._write_handoff({"reroute": (checkpoint, to)})
                return
            rows = cast(list[tuple[str, str]], self._connection.execute(
                "SELECT state,sent_to FROM handoffs WHERE checkpoint=?", (checkpoint,),
            ).fetchall())
            if not rows:
                raise LedgerError(f"unknown hand-off {checkpoint}")
            state, sent_to = rows[0]
            if state != "sent":
                hint = "; use handoff send" if state == "pending" else ""
                raise LedgerError(f"{checkpoint}: cannot reroute hand-off in state {state}{hint}")
            if sent_to != to:
                _ = self._connection.execute(
                    "UPDATE handoffs SET sent_to=?,updated_at=? WHERE checkpoint=?", (to, _now(), checkpoint),
                )

    def _handoff_plan(self, request: object) -> object:
        assert self._ticket_writer is not None
        return _decision(self._ticket_writer, "handoff", {"plan": request})

    def _merge_history(self, checkpoint: str, tip: str, merges: list[str]) -> dict[str, object]:
        descendants = (_git(self.repo, "rev-list", "--merges", "--ancestry-path",
                            f"{checkpoint}..{tip}").splitlines() if merges else [])
        return {"tip": tip, "checkpoint": checkpoint, "merges": merges, "descendants": descendants}

    def _first_merge(self, checkpoint: str, branch_point: str, branch_tip: str) -> str:
        if self._ticket_writer is None:
            branch_tip = pushed_branch_point_tip(self.repo, branch_point)
        merges = _git(self.repo, "rev-list", "--first-parent", "--reverse", "--merges", branch_tip).splitlines()
        if self._ticket_writer is not None:
            return text(self._handoff_plan({"first_merge": self._merge_history(checkpoint, branch_tip, merges)}))
        for commit in merges:
            if self._is_ancestor(checkpoint, commit):
                return commit
        # A fast-forward has no merge commit; its containing branch-point tip is the evidence.
        return branch_tip

    def handoff_merged(self, checkpoint: str, merge_commit: str = "") -> None:
        checkpoint = _git(self.repo, "rev-parse", "--verify", f"{checkpoint}^{{commit}}")
        if self._ticket_writer is not None:
            branch_point = style_reader.json_text(_decision(self._ticket_writer, "handoff", {"branch": checkpoint}))
        else:
            existing = cast(list[tuple[str]], self._connection.execute("SELECT state FROM handoffs WHERE checkpoint=?", (checkpoint,)).fetchall())
            if not existing:
                raise LedgerError(f"unknown hand-off {checkpoint}")
            branches = cast(list[tuple[str]], self._connection.execute("SELECT branch_point FROM reconciliation WHERE id=1").fetchall())
            if branches:
                branch_point = branches[0][0]
            else:
                raise LedgerError("hand-off merge requires a branch point saved by reconcile")
        branch_tip = pushed_branch_point_tip(self.repo, branch_point)
        if not self._is_ancestor(checkpoint, branch_tip):
            raise LedgerError(f"{checkpoint}: hand-off is not merged into {branch_point}")
        if merge_commit:
            actual_merge = _git(self.repo, "rev-parse", "--verify", f"{merge_commit}^{{commit}}")
            if not self._is_ancestor(checkpoint, actual_merge) or not self._is_ancestor(actual_merge, branch_tip):
                raise LedgerError(f"{checkpoint}: {merge_commit} is not merge evidence on {branch_point}")
        else:
            actual_merge = self._first_merge(checkpoint, branch_point, branch_tip)
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            if self._ticket_writer is not None:
                if _decision(self._ticket_writer, "handoff", {"merge": checkpoint}):
                    self._merge_handoff(checkpoint, actual_merge)
                return
            rows = cast(list[tuple[str]], self._connection.execute("SELECT state FROM handoffs WHERE checkpoint=?", (checkpoint,)).fetchall())
            if not rows:
                raise LedgerError(f"unknown hand-off {checkpoint}")
            state = rows[0][0]
            if state == "merged":
                return
            # A pending row merges too: ancestry on the pushed branch point is the evidence, not the notice.
            if state not in ("pending", "sent"):
                raise LedgerError(f"{checkpoint}: cannot become merged from {state}")
            self._merge_handoff(checkpoint, actual_merge)

    def pending_handoffs(self) -> tuple[dict[str, str], ...]:
        if self._ticket_source is style_config.ReaderSource.RUST:
            return tuple(cast(dict[str, str], json.loads(row)) for row in cast(list[str], self._shared_read("pending")))
        rows = cast(list[tuple[str, str, str, str, str, str]], self._connection.execute(
            "SELECT checkpoint,state,merge_commit,sent_to,created_at,updated_at FROM handoffs WHERE state!='merged' ORDER BY created_at,checkpoint",
        ).fetchall())
        return tuple(dict(zip(("checkpoint", "state", "merge_commit", "sent_to", "created_at", "updated_at"), row)) for row in rows)

    def tip_seen(self, tip: str) -> ProcessedTipReason | UnseenTip:
        tip = _git(self.repo, "rev-parse", "--verify", f"{tip}^{{commit}}")
        if self._ticket_source is style_config.ReaderSource.RUST:
            reason = cast(ProcessedTipReason | None, self._shared_read({"seen": tip}))
            return UnseenTip() if reason is None else reason
        rows = cast(list[tuple[ProcessedTipReason]], self._connection.execute(
            "SELECT reason FROM processed_tips WHERE tip=?", (tip,)).fetchall())
        return rows[0][0] if rows else UnseenTip()

    def tip_done(self, tip: str, reason: ProcessedTipReason = "linted") -> None:
        tip = _git(self.repo, "rev-parse", "--verify", f"{tip}^{{commit}}")
        with self._connection:
            self._write_row("tip-done", "INSERT INTO processed_tips(tip,processed_at,reason) VALUES (?,?,?) "
                            + "ON CONFLICT(tip) DO NOTHING", (tip, _now(), reason))

    def hold(
        self, rule: str, path: str, line: int, text: str, kind: FindingKind, before: str,
        after: str, rule_blob: str, ticket: str,
    ) -> HeldFinding:
        self._catalog = self._load_rules()
        definition = self._component_rule(rule)

        def check_pin(blob: str) -> str:
            if self._ticket_writer is not None:
                return self._record_pin(self._ticket_writer, ticket, definition, blob)
            return self._check_pin(ticket, rule, blob)

        rule_blob = check_pin(rule_blob)
        path = self._path(path)
        if self._ticket_writer is not None:
            writer = self._ticket_writer
            reach = definition.reach.crate_dir.as_posix() if isinstance(definition.reach, MemberReach) else "."
            request = {"rule": rule, "path": path, "line": line, "text": text, "blob": rule_blob,
                       "change": (kind, before, after)}
            keys = _decision(writer, "finding-site", request, reach)
            with self._connection:
                _ = self._connection.execute("BEGIN IMMEDIATE")
                _ = check_pin(rule_blob)
                while True:
                    ids = tuple(_finding_id(fields) for fields in cast(list[tuple[str | int, ...]], keys))
                    plan = json_object(_decision(writer, "finding-hold", ids, request, ticket))
                    if "keys" not in plan:
                        break
                    keys = plan["keys"]
                self._apply_rust_ticket("hold", {**plan, "revision": self.revision(), "ticket": ticket,
                                                 "path": path, "line": line, "text": text, "recorded_at": _now()})
                identity = style_reader.json_text(plan["identity"])
                finding = self._held(identity)
                if self._fold_test_file_findings(finding):
                    return self._held(identity)
                return finding

        if isinstance(definition.reach, MemberReach) and not _under(path, definition.reach.crate_dir.as_posix()):
            raise LedgerError(f"{rule}: {path} is outside rule reach")
        if kind not in ("rename", "type", "restructure") or line < 1:
            raise LedgerError("held finding requires a valid kind and positive line")
        before_lines, after_lines = before.splitlines(), after.splitlines()
        if before_lines and len(after_lines) > len(before_lines) and any(
            after_lines[start:start + len(before_lines)] == before_lines
            for start in range(len(after_lines) - len(before_lines) + 1)
        ):
            raise LedgerError(f"{rule}: after text must replace the whole before span, not keep it with added lines")
        change = (kind, before, after)
        site = (rule, path, line, text, rule_blob)
        # The first id names the site. When a different change holds it, the change gets the second id, which also names
        # the change, so a call never returns a row that holds a different change.
        finding_ids = (_finding_id(site), _finding_id((*site, *change)))

        def held_site(finding_id: str) -> HeldFinding:
            finding = self._held(finding_id)
            if isinstance(finding.state, (Unfiled, Filed)) and self._fold_test_file_findings(finding):
                return self._held(finding_id)
            return finding

        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            _ = check_pin(rule_blob)
            judging = self._judging_ticket(ticket)
            # A new judgment reads its ticket's base, including when it takes over an existing finding.
            anchor = judging[0][1] if judging else ""

            def write_hold(identity: str, *, new: bool = False) -> HeldFinding:
                now = _now()
                if new:
                    _ = self._connection.execute(
                        "INSERT INTO held_findings(finding_id,rule,path,line,text,kind,before,after,rule_blob,ticket,state,"
                        + "proposal,created_at,updated_at,anchor_commit) VALUES (?,?,?,?,?,?,?,?,?,?,'unfiled','',?,?,?)",
                        (identity, rule, path, line, text, kind, before, after, rule_blob, ticket, now, now, anchor),
                    )
                elif anchor:
                    _ = self._connection.execute(
                        "UPDATE held_findings SET ticket=?,anchor_commit=?,path=?,line=?,text=?,"
                        + "followed_from='',followed_from_line=0,followed_at='',followed_from_commit='',updated_at=? "
                        + "WHERE finding_id=? AND state IN ('unfiled','filed') AND ticket!=?",
                        (ticket, anchor, path, line, text, now, identity, ticket),
                    )
                else:
                    # Keep the proved coordinate when the ticket has no source revision.
                    _ = self._connection.execute(
                        "UPDATE held_findings SET ticket=?,updated_at=? "
                        + "WHERE finding_id=? AND state IN ('unfiled','filed') AND ticket!=?",
                        (ticket, now, identity, ticket),
                    )
                return held_site(identity)

            while True:
                rows = cast(list[tuple[str, str, str, str, int]], self._connection.execute(
                    "SELECT h.finding_id,h.kind,h.before,h.after,EXISTS "
                    + "(SELECT 1 FROM rule_body_withdrawals w WHERE w.finding_id=h.finding_id AND h.state='withdrawn') "
                    + "FROM held_findings h WHERE h.finding_id IN (?,?)", finding_ids,
                ).fetchall())
                changes = {row[0]: row[1:4] for row in rows}
                same = [finding_id for finding_id in finding_ids if changes.get(finding_id) == change]
                if not same:
                    break
                if any(row[0] == same[0] and row[4] for row in rows):
                    # Preserve withdrawn history when a body returns; repeats follow the same replacement chain.
                    finding_ids = (_finding_id((*site, *change, same[0])),
                                   _finding_id((*site, *change, same[0], "replacement")))
                    continue
                return write_hold(same[0])
            # A followed finding keeps the id of its first site. A ticket that reads its new file holds the same change
            # again, so that change returns the followed finding, the one with the nearest line.
            followed = cast(list[tuple[str, int]], self._connection.execute(
                "SELECT finding_id,line FROM held_findings WHERE rule=? AND path=? AND text=? AND kind=? AND before=? AND after=? "
                + "AND rule_blob=? AND followed_at!='' AND state IN ('unfiled','filed')", (rule, path, text, kind, before, after, rule_blob),
            ).fetchall())
            if followed:
                nearest = min(followed, key=lambda row: (abs(row[1] - line), row[0]))[0]
                return write_hold(nearest)
            free = [finding_id for finding_id in finding_ids if finding_id not in changes]
            if not free:
                raise LedgerError(f"{rule}: other changes hold both finding ids of {path}:{line}")
            return write_hold(free[0], new=True)

    def selection_version(self) -> tuple[int, int, bool]:
        """Identify local writes, external commits, and transaction boundaries."""
        return (cast(tuple[int], self._connection.execute("PRAGMA data_version").fetchone())[0],
                self._connection.total_changes - self._refill_changes, self._connection.in_transaction)

    @contextmanager
    def finding_reads(self) -> Generator[None]:
        """Share bulk finding rows and Git object checks within one selection observation."""
        if not self._finding_reads:
            self._judgment_objects.clear()
        self._finding_reads.append(HeldFindingReads())
        try:
            with self._refill_publication():
                yield
        finally:
            _ = self._finding_reads.pop()

    def _held_rows(self, where: str = "", parameters: tuple[str, ...] = (), *,
                   order_by: str = "h.created_at,h.finding_id") -> tuple[HeldFindingRow, ...]:
        """Read finding states, withdrawal reasons, and rename dispositions in one query."""
        if self._ticket_writer is not None:
            # Keep the caller's filter and the Rust row projection in one SQLite snapshot.
            query = ("SELECT style_ticket_write('decide-finding-list',"
                     + "json_array(json_object('reservation',json_group_array(finding_id)))) "
                     + "FROM (SELECT h.finding_id FROM held_findings h LEFT JOIN tickets t ON t.id=h.ticket "
                     + where + " ORDER BY " + order_by + ")")
            encoded, = cast(tuple[str], self._connection.execute(query, parameters).fetchone())
            reply = json_object(cast(object, json.loads(encoded)))
            if "refused" in reply:
                raise LedgerError(text(reply["refused"]))
            return tuple(cast(list[HeldFindingRow], reply["result"]))
        columns = ("finding_id,rule,path,line,text,kind,before,after,rule_blob,ticket,state,proposal,"
                   "build_ticket,withdrawn_by,person_read_by,duplicate_of,unwaived_by,followed_from,"
                   "followed_from_line,followed_at,declaration_gone_at,waive_provenance,waived_by")
        query = ("SELECT " + ",".join("h." + name for name in columns.split(","))
                 + ",COALESCE(w.rule_blob,''),COALESCE(r.name,''),COALESCE(r.line,0),"
                 + "COALESCE(r.text,''),COALESCE(r.kind,''),COALESCE(r.reason,''),COALESCE(t.state,''),"
                 + "CASE WHEN w.finding_id IS NULL THEN 0 ELSE 1 END,COALESCE(u.unfolded_at,'') "
                 + "FROM held_findings h LEFT JOIN rule_body_withdrawals w ON w.finding_id=h.finding_id "
                 + "LEFT JOIN fold_withdrawals u ON u.finding_id=h.finding_id "
                 + "LEFT JOIN rename_dispositions r ON r.finding_id=h.finding_id "
                 + "LEFT JOIN tickets t ON t.id=h.ticket " + where + " ORDER BY " + order_by)
        return tuple(cast(list[HeldFindingRow], self._connection.execute(query, parameters).fetchall()))

    def _held(self, finding_id: str) -> HeldFinding:
        if self._ticket_writer is not None:
            rows = tuple(cast(list[HeldFindingRow], _decision(self._ticket_writer, "finding-row", finding_id)))
        else:
            rows = self._held_rows("WHERE h.finding_id=?", (finding_id,))
        if not rows:
            raise LedgerError(f"unknown held finding {finding_id}")
        return self._held_from(rows[0])

    def _held_from(self, row: HeldFindingRow) -> HeldFinding:
        """Decode the same state for bulk reads and point reads."""
        state: HeldState
        match row[10]:
            case "filed":
                state = Filed(Path(row[11]))
            case "waived":
                state = Waived()
            case "built":
                state = Built(Path(row[11]))
            case "withdrawn" if isinstance(row[30], str):
                reason = row[30]
                state = Withdrawn(Path(row[11]) if row[11] else NoDecision(),
                                  RuleBodyChanged(row[23]) if reason == "body" else FoldUndone(row[31]) if reason == "unfolded" else
                                  DuplicateOf(row[15]) if reason == "duplicate" else DeclarationGone(row[20]) if reason == "gone"
                                  else ExceptionVerdict(row[13]) if reason == "exception" else JudgedAgain(row[13]))
            case "withdrawn":
                state = Withdrawn(Path(row[11]) if row[11] else NoDecision(),
                                  RuleBodyChanged(row[23]) if row[30] else FoldUndone(row[31]) if row[31] else
                                  DuplicateOf(row[15]) if row[15] else DeclarationGone(row[20]) if row[20]
                                  else ExceptionVerdict(row[13]) if row[11] else JudgedAgain(row[13]))
            case "unfiled":
                state = Unfiled()
        provenance = WaiveProvenance(row[21])
        actor: WaiveActor | NoRecordedWaiveActor = NoRecordedWaiveActor()
        if row[22]:
            if provenance == WaiveProvenance.UNIT:
                actor = WaiveByUnit(row[22])
            elif provenance == WaiveProvenance.PERSON:
                actor = WaiveByPerson(row[22])
            elif provenance == WaiveProvenance.LEDGER:
                actor = WaiveByLedger()
        return HeldFinding(row[0], row[1], row[2], row[3], row[4], row[5], row[6], row[7], row[8], row[9], state, BuildTicket(row[12]) if row[12] else NoBuildTicket(),
                           ReadByPerson(row[14]) if row[14] else NotReadByPerson(), WaiveUndoneBy(row[16]) if row[16] else NoWaiveUndo(),
                           FollowedDeclaration(row[17], row[18], row[19]) if row[19] else NotFollowed(), provenance, actor,
                           self._rename_disposition(row[24:29]))

    def rename_disposition(self, finding_id: str) -> OuterBindingBlocked | OuterBindingUnproved | NoOuterBindingBlock:
        rows = cast(list[tuple[str, int, str, str, str]], self._connection.execute(
            "SELECT name,line,text,kind,reason FROM rename_dispositions WHERE finding_id=?", (finding_id,),
        ).fetchall())
        return self._rename_disposition(rows[0] if rows else ("", 0, "", "", ""))

    def _rename_disposition(self, row: tuple[str, int, str, str, str]) -> OuterBindingBlocked | OuterBindingUnproved | NoOuterBindingBlock:
        name, line, text, kind, reason = row
        if not kind:
            return NoOuterBindingBlock()
        if kind == "unproved":
            return OuterBindingUnproved(reason, line, text)
        return OuterBindingBlocked(f"rename blocked by outer binding {name!r} at line {line}", name, line, text)

    def judged_commit(self, finding: HeldFinding) -> JudgedCommit | NoJudgedCommit:
        """Read the judging result for build verification. Use finding_anchor to read source coordinates."""
        return self._judged_from(self._judging_ticket(finding.ticket))

    def _finding_history(self, finding: HeldFinding) -> FindingSourceHistory:
        """Reload a history when another finding's read clears the site rows."""
        identity = finding.finding_id
        if identity not in self._finding_histories:
            self._load_site_rows((finding,))
        try:
            return self._finding_histories[identity]
        except KeyError:
            raise LedgerError(f"unknown held finding {identity}") from None

    def _anchor_read(self, writer: style_reader.TicketWriter, judging: JudgingTicket, read: str,
                     finding: HeldFinding | None = None, recorded: str = "") -> dict[str, object]:
        resolved: dict[str, str] = {}
        request: dict[str, object] = {"read": read, "judging": judging, "recorded": recorded, "resolved": resolved}
        if finding is not None:
            request["expected"] = finding.text
            if isinstance(finding.follow, FollowedDeclaration):
                request["follow"] = finding.follow.commit
        while True:
            reply = json_object(_decision(writer, "finding-anchor", request))
            if "resolve" in reply:
                revision = text(reply["resolve"])
                result = self._resolve_judgment(revision)
                resolved[revision] = result.commit if isinstance(result, JudgedCommit) else ""
            elif finding is not None and "blobs" in reply:
                request["blobs"] = {commit: self._tip(commit).blobs.get(finding.path, "")
                                    for commit in map(text, json_list(reply["blobs"]))}
            elif finding is not None and "lines" in reply:
                lines: dict[str, str] = {}
                for commit in map(text, json_list(reply["lines"])):
                    try:
                        source = self._site_source(self._tip(commit), finding.path)
                        lines[commit] = source.lines[finding.line - 1] if 1 <= finding.line <= len(source.lines) else ""
                    except UnicodeDecodeError:
                        lines[commit] = ""
                request["lines"] = lines
            elif finding is not None and "continuity" in reply:
                base, checkpoint = map(text, json_list(reply["continuity"]))
                request["continuity"] = (self._is_ancestor(base, checkpoint)
                                         and self._unchanged_site_lines(base, checkpoint, finding.path).get(finding.line) == finding.line)
            else:
                return reply

    def _anchor_candidates(self, finding: HeldFinding) -> tuple[str, ...]:
        history = self._finding_history(finding)
        candidates = ((finding.follow.commit,) if isinstance(finding.follow, FollowedDeclaration)
                      else (history.anchor_commit,) if history.anchor_commit else history.judging[0] if history.judging else ())
        return tuple(dict.fromkeys(resolved.commit for candidate in candidates if candidate
                                  if isinstance(resolved := self._judged_from(((candidate, ""),)), JudgedCommit)))

    def finding_anchor(self, finding: HeldFinding) -> FindingAnchor | NeedsJudgment:
        """Prove the coordinate once per finding row; a new row or ticket invalidates its evidence."""
        self._load_site_rows((finding,))
        if finding not in self._finding_anchors:
            self._finding_anchors[finding] = self._prove_finding_anchor(finding)
        return self._finding_anchors[finding]

    def _prove_finding_anchor(self, finding: HeldFinding) -> FindingAnchor | NeedsJudgment:
        history = self._finding_history(finding)
        if self._ticket_writer is not None:
            reply = self._anchor_read(self._ticket_writer, history.judging, "proof", finding, history.anchor_commit)
            if "reason" in reply:
                return NeedsJudgment(text(reply["reason"]))
            return FindingAnchor(text(reply["commit"]), finding.path, finding.line)
        candidates = self._anchor_candidates(finding)
        if isinstance(finding.follow, FollowedDeclaration) or history.anchor_commit:
            if not candidates:
                return NeedsJudgment("last follow commit is missing" if isinstance(finding.follow, FollowedDeclaration)
                                     else "recorded anchor commit is missing")
            return FindingAnchor(candidates[0], finding.path, finding.line)
        if not history.judging:
            return NeedsJudgment("no judging ticket for source anchor")
        # Identical blobs give the same coordinate at either commit, even for descriptive legacy text.
        if len(candidates) == 2:
            checkpoint, base = candidates
            blob = self._tip(base).blobs.get(finding.path)
            if blob and blob == self._tip(checkpoint).blobs.get(finding.path):
                return FindingAnchor(base, finding.path, finding.line)
        matches: list[str] = []
        for candidate in candidates:
            try:
                source = self._site_source(self._tip(candidate), finding.path)
            except UnicodeDecodeError:
                continue
            if (1 <= finding.line <= len(source.lines) and source.lines[finding.line - 1].strip()
                    and source.lines[finding.line - 1].strip() == finding.text.strip()):
                matches.append(candidate)
        if not matches:
            return NeedsJudgment("no source anchor matches the stored coordinate")
        if len(matches) == 2:
            checkpoint, base = matches
            if (not self._is_ancestor(base, checkpoint)
                    or self._unchanged_site_lines(base, checkpoint, finding.path).get(finding.line) != finding.line):
                return NeedsJudgment("source anchor is ambiguous between base and checkpoint")
            return FindingAnchor(base, finding.path, finding.line)
        return FindingAnchor(matches[0], finding.path, finding.line)

    def judged_again_without(self, finding: HeldFinding, definition: Rule) -> SupersedingJudgment | NotJudgedAgain:
        """The judgment that read the finding's changed file again and did not hold it, as withdrawal reads it."""
        return self._judged_again_without(finding, definition, self._synced_tip())

    def _judging_ticket(self, ticket_id: str) -> JudgingTicket:
        if self._ticket_writer is not None:
            origin = cast(tuple[str, str] | None, _decision(self._ticket_writer, "finding-origin", ticket_id))
            return ((origin[0], origin[1]),) if origin else ()
        return tuple(cast(list[tuple[str, str]], self._connection.execute(
            "SELECT checkpoint,base FROM tickets WHERE id=?", (ticket_id,),
        ).fetchall()))

    def _judged_from(self, judging: JudgingTicket) -> JudgedCommit | NoJudgedCommit:
        """The judging ticket's checkpoint, else its start, from its row as read; reads git and not the ledger."""
        if self._ticket_writer is not None:
            commit = text(self._anchor_read(self._ticket_writer, judging, "judgment")["commit"])
            return JudgedCommit(commit) if commit else NoJudgedCommit()
        for commit in (commit for commit in (judging[0] if judging else ()) if commit):
            judged = self._resolve_judgment(commit)
            if isinstance(judged, JudgedCommit):
                return judged
        return NoJudgedCommit()

    def _resolve_judgment(self, commit: str) -> JudgedCommit | NoJudgedCommit:
        if self._maintaining_findings:
            self._finding_objects.add(commit)
        if commit not in self._resolved_commits:
            resolved = _git_bytes(self.repo, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}", answers=GitExitAnswers(frozenset({0, 1})))
            self._resolved_commits[commit] = NoJudgedCommit() if resolved.returncode else JudgedCommit(resolved.stdout.decode().strip())
        return self._resolved_commits[commit]

    def held_findings(self, selection: AllHeldFindings | HeldFindingsInState | UnfiledFindingsFromOpenTickets) -> tuple[HeldFinding, ...]:
        if self._ticket_writer is not None:
            request = ({"state": selection.state} if isinstance(selection, HeldFindingsInState)
                       else "open" if isinstance(selection, UnfiledFindingsFromOpenTickets) else "all")
            if not self._finding_reads:
                selected = _decision(self._ticket_writer, "finding-list", request)
                return tuple(self._held_from(row) for row in cast(list[HeldFindingRow], selected))
            stage = self._finding_reads[-1]
            version = self.selection_version()
            if stage.version != version:
                stage.rows = tuple(cast(list[HeldFindingRow], _decision(self._ticket_writer, "finding-list", "all")))
                stage.findings = tuple(self._held_from(row) for row in stage.rows)
                stage.version = version
            if isinstance(selection, AllHeldFindings):
                return stage.findings
            indices = _decision(self._ticket_writer, "finding-indices", request, [(row[10], row[29]) for row in stage.rows])
            return tuple(stage.findings[index] for index in cast(list[int], indices))
        if self._finding_reads:
            stage = self._finding_reads[-1]
            version = self.selection_version()
            if stage.version != version:
                stage.rows = self._held_rows()
                stage.findings = tuple(self._held_from(row) for row in stage.rows)
                stage.version = version
            rows = stage.rows
        else:
            where = ("WHERE h.state='unfiled' AND t.state IN ('assigned','checkpointed')"
                     if isinstance(selection, UnfiledFindingsFromOpenTickets)
                     else "WHERE h.state=?" if isinstance(selection, HeldFindingsInState) else "")
            parameters = (selection.state,) if isinstance(selection, HeldFindingsInState) else ()
            return tuple(self._held_from(row) for row in self._held_rows(where, parameters))
        return tuple(finding for row, finding in zip(rows, stage.findings)
                     if (not isinstance(selection, HeldFindingsInState) or row[10] == selection.state)
                     and (not isinstance(selection, UnfiledFindingsFromOpenTickets)
                          or (row[10] == "unfiled" and row[29] in ("assigned", "checkpointed"))))

    def structure_phase_findings(self, ticket: TicketRecord) -> tuple[HeldFinding, ...]:
        """Read open sites in the ticket files and waived sites in its cell rules."""
        if self._ticket_writer is not None:
            request = {"structure": {"rules": ticket["rules"], "files": ticket["files"], "cells": ticket["cells"]}}
            selected = _decision(self._ticket_writer, "finding-list", request)
            return tuple(self._held_from(row) for row in cast(list[HeldFindingRow], selected))
        if not ticket["cells"]:
            return ()
        rows = self._held_rows(
            "WHERE (h.state NOT IN ('waived','built','withdrawn') "
            + "AND h.rule IN (SELECT value FROM json_each(?)) "
            + "AND h.path IN (SELECT value FROM json_each(?))) "
            + "OR (h.state='waived' AND h.rule IN (SELECT value FROM json_each(?)))",
            (json.dumps(ticket["rules"]), json.dumps(ticket["files"]),
             json.dumps(sorted({rule for rule, _ in ticket["cells"]}))),
        )
        return tuple(self._held_from(row) for row in rows)

    def line_counts(self, commit: str, paths: tuple[str, ...]) -> dict[str, int]:
        """Store strict UTF-8 splitlines counts by immutable blob identity."""
        if not paths:
            return {}
        tip = self._tip(commit, facts=TipFacts.ON_DEMAND)
        blobs = {path: tip.blobs[path] for path in paths if path in tip.blobs}
        store = str(self.git_common_directory(self.repo))
        counts: dict[str, int] = {}
        unread: dict[str, str] = {}
        facts = RefillFacts(self._connection, store, "", rust=self._ticket_writer is not None)
        if facts.rust:
            objects = tuple(dict.fromkeys(blobs.values()))
            counts, required_ids, missing = cast(tuple[dict[str, int], list[str], list[str]], facts.rust(
                "lookup-counts", store, objects, tuple(self._refill_available_blobs.intersection(objects))))
            unread = {blob: blob for blob in missing}
            required = {blob: blob for blob in required_ids}
        else:
            for blob in dict.fromkeys(blobs.values()):
                row = cast(tuple[int] | None, self._connection.execute(
                    "SELECT line_count FROM refill_objects WHERE object_store=? AND object_id=? "
                    + "AND reader_version=1 AND fact_kind='line_count' AND fact_key=''",
                    (store, blob)).fetchone())
                if row is None:
                    unread[blob] = blob
                else:
                    counts[blob] = row[0]
            required = {blob: blob for blob in blobs.values() if blob not in self._refill_available_blobs or blob in unread}
        if facts.rust and required:
            reply = _rule_request.read("line_counts", repo=str(self.repo), blobs=list(required), cached=sorted(counts.keys() & required.keys()))
            if "status" in reply:
                raise GitReadFailed(("git", "-C", str(self.repo), "cat-file", "--batch"),
                                    style_reader.json_integer(reply["status"]), style_reader.json_text(reply["stderr"]))
            if "invalid_utf8" in reply:
                # Preserve the original bytes, offset and reason in UnicodeDecodeError.
                _ = bytes(cast(list[int], reply["invalid_utf8"])).decode()
                raise LedgerError("invalid UTF-8 refusal for a readable blob")
            counts.update(cast(dict[str, int], reply["counts"]))
            self._refill_available_blobs.update(required)
        elif required:
            for blob, content in blob_contents(self.repo, required):
                if blob in unread:
                    counts[blob] = len(content.decode().replace("\r\n", "\n").replace("\r", "\n").splitlines())
                self._refill_available_blobs.add(blob)
        if unread:
            transaction = self._connection.in_transaction
            before = self._connection.total_changes
            if facts.rust:
                _ = facts.rust("save-counts", store, [(blob, counts[blob]) for blob in unread])
            else:
                _ = self._connection.executemany(
                    "INSERT OR IGNORE INTO refill_objects (object_store,object_id,reader_version,fact_kind,fact_key,line_count) VALUES (?,?,1,'line_count','',?)",
                    ((store, blob, counts[blob]) for blob in unread))
            self._refill_changes += self._connection.total_changes - before
            if not transaction:
                self._connection.commit()
        result = {path: counts[blob] for path, blob in blobs.items()}
        for path in paths:
            if path not in result:
                result[path] = len(_git_bytes(self.repo, "show", f"{commit}:{path}").stdout.decode().splitlines())
        return result

    def _cell_finding_states(self, rule: str, path: str, commit: str, *, live: bool = False) -> tuple[tuple[str, HeldStateName], ...]:
        """Map each finding to its rule cell without loading unrelated finding evidence."""
        definition = self._component_rule(rule)
        tip = self._tip(commit)
        if self._ticket_writer is not None:
            selected = cast(list[tuple[str, HeldStateName]], _decision(self._ticket_writer, "finding-cell", rule, path,
                            tip.crate_dirs, live, definition.tier, definition.input_scope))
            return tuple((identity, state) for identity, state in selected)
        rows = cast(list[tuple[str, str, HeldStateName]], self._connection.execute(
            "SELECT finding_id,path,state FROM held_findings WHERE rule=? ORDER BY created_at,finding_id", (rule,),
        ).fetchall())
        return tuple((finding_id, state) for finding_id, site, state in rows
                     if _finding_cell(definition, site, tip) == path and (not live or state in ("unfiled", "filed")))

    def _cell_findings(self, rule: str, path: str, commit: str) -> tuple[HeldFinding, ...]:
        """Every finding whose site maps to this rule's cell at the commit, in any state."""
        return tuple(self._held(finding_id) for finding_id, _ in self._cell_finding_states(rule, path, commit))

    def _open_cell_finding_ids(self, rule: str, path: str, commit: str) -> tuple[str, ...]:
        """Use the held-verdict rule to select live findings for a cell."""
        return tuple(finding_id for finding_id, _ in self._cell_finding_states(rule, path, commit, live=True))

    def _holding_inputs(self, writer: style_reader.TicketWriter, definition: Rule, path: str,
                        tip: RepositoryTip, rule_blob: str) -> tuple[str, ...]:
        rule = definition.rule_id
        findings = _decision(writer, "finding-inputs", rule, path, tip.crate_dirs, rule_blob, definition.blob,
                             bool(definition.judgment_identity), definition.input_scope, definition.tier, tip.blobs.get(path))
        if isinstance(findings, dict):
            return tuple(cast(list[str], cast(dict[str, object], findings)["conflicts"]))
        result = self._ticket_coverage(holdings={"rule": rule, "pin": rule_blob, "path": path,
                                               "commit": tip.commit, "findings": findings})
        return tuple(cast(list[str], result["conflicts"]))

    def _same_input_open_findings(self, rule: str, path: str, tip: RepositoryTip, rule_blob: str) -> tuple[str, ...]:
        """Prove that a live finding and a clean judgment read the same rule and cell inputs."""
        definition = self._component_rule(rule)
        scope = _cell_scope(definition, path, tip)
        contradictions: list[str] = []
        for finding_id in self._open_cell_finding_ids(rule, path, tip.commit):
            finding = self._held(finding_id)
            if not rule_catalog.judged_text_unchanged(finding.rule_blob, definition, compared_blob=rule_blob):
                continue
            self._load_site_rows((finding,))
            judged_path = finding.follow.from_path if isinstance(finding.follow, FollowedDeclaration) else finding.path
            judgments = [(cell, row) for cell, row in self._site_holding_rows.get((rule, finding.ticket), ())
                         if _under(judged_path, cell)
                         and rule_catalog.judged_text_unchanged(row.rule_blob, definition, compared_blob=finding.rule_blob)]
            if judgments:
                _, row = max(judgments, key=lambda judgment: len(judgment[0]))
                if self._judgment_inputs_match(row, tip, scope, path, None):
                    contradictions.append(finding.finding_id)
                continue
            anchor = self.finding_anchor(finding)
            if not isinstance(anchor, FindingAnchor):
                continue
            original = self._tip(anchor.commit)
            if _finding_cell(definition, anchor.path, original) != path:
                continue
            if self._fingerprint(original, scope, path) == self._fingerprint(tip, scope, path):
                contradictions.append(finding.finding_id)
        return tuple(contradictions)

    def proposal_findings(self, proposal: Path) -> tuple[HeldFinding, ...]:
        if self._ticket_writer is not None:
            selected = cast(list[HeldFindingRow], _decision(self._ticket_writer, "finding-proposal", str(proposal)))
            return tuple(self._held_from(row) for row in selected)
        rows = self._held_rows("WHERE h.proposal=?", (str(proposal),))
        return tuple(self._held_from(row) for row in rows)

    def proposal_paths(self) -> tuple[Path, ...]:
        """Every issue that holds a finding, in any state."""
        if self._ticket_writer is not None:
            return tuple(Path(path) for path in cast(list[str], _decision(self._ticket_writer, "finding-paths")))
        rows = cast(list[tuple[str]], self._connection.execute(
            "SELECT DISTINCT proposal FROM held_findings WHERE proposal<>'' ORDER BY proposal",
        ).fetchall())
        return tuple(Path(row[0]) for row in rows)

    def open_build_finding_ids(self) -> frozenset[str]:
        """Filed findings that a ticket which is not final holds."""
        if self._ticket_writer is not None:
            return frozenset(cast(list[str], _decision(self._ticket_writer, "finding-builds")))
        rows = cast(list[tuple[str]], self._connection.execute(
            "SELECT h.finding_id FROM held_findings h JOIN tickets t ON t.id=h.build_ticket "
            + "WHERE h.state='filed' AND t.state NOT IN ('merged','dropped')",
        ).fetchall())
        return frozenset(row[0] for row in rows)

    def moved_findings(self, source: Path) -> dict[str, Path]:
        """The decision of each finding that a migration moved from source."""
        rows = cast(list[tuple[str, str]], self._connection.execute(
            "SELECT finding_id,proposal FROM held_findings WHERE moved_from=? ORDER BY finding_id", (str(source),),
        ).fetchall())
        return {finding_id: Path(proposal) for finding_id, proposal in rows}

    def move_issue_findings(self, source: Path, decisions: Mapping[str, Path]) -> None:
        """Move each finding from source to its decision in one transaction, and record source.

        A finding that an earlier run moved from source stays as it is.
        """
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            now = _now()
            moved = self.moved_findings(source) if self._ticket_writer is None else {}
            for finding_id, decision in sorted(decisions.items()):
                if self._ticket_writer is not None:
                    if not _decision(self._ticket_writer, "finding-move", finding_id, str(source), str(decision)):
                        continue
                else:
                    if finding_id in moved:
                        if moved[finding_id] != decision:
                            raise LedgerError(f"{finding_id}: moved from {source} to {moved[finding_id]}, not {decision}")
                        continue
                    finding = self._held(finding_id)
                    if not isinstance(finding.state, Filed) or finding.state.proposal != source:
                        raise LedgerError(f"{finding_id}: finding is not filed to {source}")
                    if isinstance(finding.build_ticket, BuildTicket):
                        ticket = self._ticket(finding.build_ticket.ticket)
                        if ticket["state"] not in FINAL_TICKET_STATES:
                            raise LedgerError(f"{finding_id}: live build ticket {ticket['id']}")
                if self._ticket_source is style_config.ReaderSource.RUST:
                    self._apply_rust_ticket("move-issue", {
                        "revision": self.revision(), "recorded_at": now, "identity": finding_id,
                        "source": str(source), "proposal": str(decision),
                    })
                else:
                    _ = self._connection.execute(
                        "UPDATE held_findings SET proposal=?,moved_from=?,updated_at=? WHERE finding_id=?",
                        (str(decision), str(source), now, finding_id),
                    )

    def withdraw_duplicates(self, duplicates: Iterable[BareDuplicate]) -> None:
        """Withdraw each bare duplicate into its decision in one transaction, and record the finding it duplicates.

        A row filed to another issue moves to the decision and records that issue, so a rerun credits it there.
        A row already withdrawn as the same duplicate stays as it is.
        """
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            now = _now()
            for duplicate in sorted(duplicates, key=lambda item: item.finding_id):
                if self._ticket_writer is not None:
                    selected = _decision(self._ticket_writer, "finding-duplicate", duplicate.finding_id,
                                         str(duplicate.decision), duplicate.qualified)
                    if selected is None:
                        continue
                    source = Path(style_reader.json_text(selected))
                else:
                    finding = self._held(duplicate.finding_id)
                    if finding.state == Withdrawn(duplicate.decision, DuplicateOf(duplicate.qualified)):
                        continue
                    if not isinstance(finding.state, (Filed, Built)):
                        raise LedgerError(f"{duplicate.finding_id}: cannot withdraw a {held_state_name(finding.state)} finding as a duplicate")
                    if isinstance(finding.build_ticket, BuildTicket):
                        ticket = self._ticket(finding.build_ticket.ticket)
                        if ticket["state"] not in FINAL_TICKET_STATES:
                            raise LedgerError(f"{duplicate.finding_id}: build ticket {ticket['id']} still holds the finding")
                    source = finding.state.proposal
                if self._ticket_source is style_config.ReaderSource.RUST:
                    self._apply_rust_ticket("duplicate", {
                        "revision": self.revision(), "recorded_at": now, "identity": duplicate.finding_id,
                        "source": str(source), "proposal": str(duplicate.decision), "qualified": duplicate.qualified,
                    })
                else:
                    _ = self._connection.execute(
                        "UPDATE held_findings SET state='withdrawn',built_at='',duplicate_of=?,withdrawn_by=0,proposal=?,"
                        + "moved_from=CASE WHEN ?=proposal THEN moved_from ELSE ? END,updated_at=? WHERE finding_id=?",
                        (duplicate.qualified, str(duplicate.decision), str(duplicate.decision), str(source), now, duplicate.finding_id),
                    )

    def record_candidate(self, ticket: str, path: str, line: int, idea: str) -> None:
        if self._ticket_writer is not None:
            with self._connection:
                _ = self._connection.execute("BEGIN IMMEDIATE")
                reply = json_object(_decision(self._ticket_writer, "record-candidate", ticket, path, line, idea))
                self._apply_rust_ticket("candidate", {**json_object(reply["candidate"]), "now": _now()})
            return
        path = self._path(path)
        if line < 1 or not idea.strip() or len(idea.splitlines()) != 1:
            raise LedgerError("candidate requires a positive line and one line of text")
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            owner = self._ticket(ticket)
            _ = self._connection.execute(
                "INSERT INTO rule_candidates VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                (ticket, owner["unit"], path, line, idea, _now()),
            )

    def drop_candidates(self, idea: str) -> int:
        """Remove every candidate with exactly this idea text. Returns how many it removed."""
        with self._connection:
            if self._ticket_source is style_config.ReaderSource.RUST:
                if not self._connection.in_transaction:
                    _ = self._connection.execute("BEGIN IMMEDIATE")
                reply = self._write_rust_ticket("drop-candidates", (idea,))
                removed = reply.get("count")
                if reply.get("status") != "removed" or type(removed) is not int or removed < 0:
                    raise LedgerError("invalid candidate removal count")
            else:
                removed = self._connection.execute("DELETE FROM rule_candidates WHERE idea=?", (idea,)).rowcount
        if not removed:
            raise LedgerError(f"no rule candidate has the idea {idea!r}")
        return removed

    def rule_candidates(self) -> tuple[RuleCandidate, ...]:
        rows = cast(list[tuple[str, str, str, int, str, str]], self._connection.execute(
            "SELECT ticket,unit,path,line,idea,created_at FROM rule_candidates ORDER BY created_at,ticket,path,line,idea",
        ).fetchall())
        return tuple(RuleCandidate(*row) for row in rows)

    @staticmethod
    def _actor_inputs(writer: style_reader.TicketWriter, actor: WaiveActor,
                      names: Iterable[str], *, decline: bool) -> tuple[WaiveProvenance, str, tuple[str, ...]]:
        match cast(object, actor):
            case WaiveByPerson(person):
                kind, by = "person", person
            case WaiveByUnit(ticket):
                kind, by = "unit", ticket
            case WaiveByLedger():
                kind, by = "ledger", ""
            case _:
                kind, by = "", ""
        source, author, ids = json_list(_decision(writer, "finding-actor", kind, by, decline, tuple(names)))
        return WaiveProvenance(text(source)), text(author), tuple(cast(list[str], ids))

    def _rust_decline(self, writer: style_reader.TicketWriter, ids: tuple[str, ...], words: str,
                      provenance: WaiveProvenance, by: str) -> dict[str, DeclineOutcome]:
        if not ids:
            return {}
        encoded = json.dumps(ids)

        def selected() -> tuple[HeldFindingRow, ...]:
            return self._held_rows("JOIN json_each(?) AS chosen ON h.finding_id=chosen.value",
                                   (encoded,), order_by="chosen.key")

        revision = self.revision()
        findings = selected()
        current = _decision(writer, "finding-decline", ids, [row[0] for row in findings])
        commit = self.synced_commit()
        with _rule_request.session(_requirements(writer)):
            result = self._ticket_coverage(decline={"commit": commit, "current": current})
        groups = cast(list[tuple[str, str, list[str], str]], result["decisions"])
        outcomes: dict[str, DeclineOutcome] = {identity: InputChangedSinceJudged()
                                              for identity in cast(list[str], result["unknown"])}
        with self._write_transaction(immediate=True):
            plan = json_object(_decision(writer, "finding-decline-cells", groups, ids, result["unknown"],
                                         revision, commit, findings))
            if "retry" in plan:
                raise ChangedBeforeLock(text(plan["retry"]))
            rows = json_list(plan["rows"])
            now = _now()
            judgments = [(number(identity), _now()) for identity in json_list(plan["updates"])]
            for (_, _, members, answer), row in zip(groups, rows, strict=True):
                read = self._held_row(row)
                outcome = self._decline_result(read, answer)
                for identity in members:
                    outcomes[identity] = outcome
            self._apply_rust_ticket("waive-held", {
                "revision": revision, "identities": ids, "recorded_at": now,
                "provenance": provenance, "actor": by, "detail": words, "judgments": judgments,
            })
        return {identity: outcomes[identity] for identity in ids}

    def decline_findings(self, finding_ids: Iterable[str], words: str, actor: DeclineActor) -> dict[str, DeclineOutcome]:
        """Waive the findings, and with the words each judgment cell that no other finding holds.

        The catalog, the synced tip and each cell's decision come before the write lock; if the rows they
        rest on change before the lock, the decline starts again.
        """
        if self._ticket_writer is not None:
            provenance, by, ids = self._actor_inputs(self._ticket_writer, actor, finding_ids, decline=True)
        else:
            ids = tuple(dict.fromkeys(finding_ids))
            match cast(object, actor):
                case (WaiveByPerson() | WaiveByLedger()) as decline_actor:
                    provenance, by = _waive_actor_record(decline_actor)
                case _:
                    raise LedgerError("decline requires a person or the ledger")

        def attempt() -> dict[str, DeclineOutcome]:
            if self._ticket_writer is not None:
                return self._rust_decline(self._ticket_writer, ids, words, provenance, by)
            findings = tuple(self._held(finding_id) for finding_id in ids)
            # A newer verdict withdrew a withdrawn finding, so a decline does not make it waived.
            resolved = next((finding for finding in findings if isinstance(finding.state, (Built, Withdrawn))), None)
            if resolved is not None:
                raise LedgerError(f"{resolved.finding_id}: finding already {held_state_name(resolved.state)}")
            if not findings:
                return {}
            commit = self.synced_commit()
            tip = self._tip(commit)
            self._catalog = self._load_rules()
            definitions: dict[str, Rule | UnknownRule] = {}
            for rule in sorted({finding.rule for finding in findings}):
                try:
                    definitions[rule] = self._component_rule(rule)
                except GitReadFailed:
                    raise
                except LedgerError:
                    definitions[rule] = UnknownRule()

            def still_held() -> set[tuple[str, str]]:
                """The cells that a finding outside this decline still holds."""
                remaining = cast(list[tuple[str, str, str]], self._connection.execute(
                    "SELECT finding_id,rule,path FROM held_findings WHERE state NOT IN ('waived','built','withdrawn')",
                ).fetchall())
                return {(rule, _finding_cell(definition, path, tip)) for finding_id, rule, path in remaining
                        if finding_id not in ids and rule in definitions and isinstance(definition := definitions[rule], Rule)}

            cells: dict[tuple[str, str], tuple[Rule, list[HeldFinding]]] = {}
            outcomes: dict[str, DeclineOutcome] = {}
            for finding in findings:
                definition = definitions[finding.rule]
                if isinstance(definition, UnknownRule):
                    outcomes[finding.finding_id] = InputChangedSinceJudged()
                else:
                    cells.setdefault((finding.rule, _finding_cell(definition, finding.path, tip)), (definition, []))[1].append(finding)
            held_by_others = still_held() & cells.keys()
            reads = {cell: self.newest_held_judgment(*cell) for cell in cells}
            decisions = {cell: self.decline_outcome(reads[cell], cell[1], definition, tip, members, cell in held_by_others)
                         for cell, (definition, members) in cells.items()}
            with self._write_transaction(immediate=True):
                if (tuple(self._held(finding_id) for finding_id in ids) != findings or self.synced_commit() != commit
                        or still_held() & cells.keys() != held_by_others
                        or any(self.newest_held_judgment(*cell) != read for cell, read in reads.items())):
                    raise ChangedBeforeLock("the findings or their judgments changed while they were declined; rerun")
                now = _now()
                _ = self._connection.executemany("UPDATE held_findings SET state='waived',built_at='',waive_provenance=?,waived_by=?,updated_at=? WHERE finding_id=?",
                                                 [(provenance, by, now, finding.finding_id) for finding in findings])
                for cell, read in reads.items():
                    if isinstance(read, NewestHeldJudgment) and isinstance(decisions[cell], CellWaived):
                        _ = self._connection.execute(
                            "UPDATE judgments SET verdict='waived',verdict_detail=?,recorded_at=? WHERE id=?",
                            (words, _now(), read.judgment_id),
                        )
            for cell, (_, members) in cells.items():
                for finding in members:
                    outcomes[finding.finding_id] = decisions[cell]
            return {finding.finding_id: outcomes[finding.finding_id] for finding in findings}

        return self._retry(attempt)

    def newest_held_judgment(self, rule: str, path: str) -> NewestHeldJudgment | NoHeldJudgment:
        if self._ticket_writer is not None:
            return self._held_row(_decision(self._ticket_writer, "finding-newest", rule, path))
        rows = cast(list[tuple[int, str, str, str, str, str, str, str, str, str, str]], self._connection.execute(
            'SELECT id,rule,path,"commit",ticket,worker,rule_blob,input_scope,input_fingerprint,declared_scope,read_files FROM active_judgments '
            + "WHERE rule=? AND path=? AND verdict='held' ORDER BY recorded_at DESC,id DESC LIMIT 1",
            (rule, path),
        ).fetchall())
        if not rows:
            return NoHeldJudgment()
        row = rows[0]
        newest = cast(tuple[int], self._connection.execute(
            "SELECT id FROM active_judgments WHERE rule=? AND path=? ORDER BY recorded_at DESC,id DESC LIMIT 1",
            (rule, path),
        ).fetchone())[0]
        return self._held_row((*row, newest))

    @staticmethod
    def _held_row(selected: object) -> NewestHeldJudgment | NoHeldJudgment:
        if selected is None:
            return NoHeldJudgment()
        row = cast(tuple[int, str, str, str, str, str, str, str, str, str, str, int], selected)
        newest = row[11]
        inputs = Judgment(row[6], row[8], row[3], "held", CellInputScope(row[7]), DeclaredInputScope(row[9]), _read_files(row[10]))
        return NewestHeldJudgment(row[0], HeldJudgment(*row[1:7]), inputs, newest)

    @staticmethod
    def _decline_result(read: NewestHeldJudgment | NoHeldJudgment, answer: str) -> DeclineOutcome:
        if isinstance(read, NoHeldJudgment):
            if answer == "missing":
                return read
        elif answer == "changed":
            return InputChangedSinceJudged()
        elif answer == "held":
            return CellStillHeld(read.judgment)
        elif answer == "waived":
            return CellWaived(read.judgment)
        raise ChangedBeforeLock("the held judgment changed during decline")

    def decline_outcome(self, held: NewestHeldJudgment | NoHeldJudgment, path: str, definition: Rule, tip: RepositoryTip,
                        members: list[HeldFinding], held_by_others: bool) -> DeclineOutcome:
        """What declining the members does to the cell's held judgment; it writes nothing."""
        if isinstance(held, NoHeldJudgment):
            return held
        try:
            unchanged = (self._judgment_inputs_match(held.inputs, tip, _cell_scope(definition, path, tip), path, definition.family)
                         and self._is_ancestor(held.inputs.commit, tip.commit))
        except GitReadFailed:
            raise
        except LedgerError:
            unchanged = False
        if (held.cell_newest_id != held.judgment_id or not rule_catalog.judged_text_unchanged(held.inputs.rule_blob, definition)
                or any(not rule_catalog.judged_text_unchanged(finding.rule_blob, definition) for finding in members) or not unchanged):
            return InputChangedSinceJudged()
        if held_by_others:
            return CellStillHeld(held.judgment)
        return CellWaived(held.judgment)

    def _test_file_destination(self, finding: HeldFinding) -> TestFileDestination | SeparateItemMove:
        """Find the sibling test file's module declaration in its anchored repository tree."""
        anchor, = cast(tuple[str], self._connection.execute(
            "SELECT anchor_commit FROM held_findings WHERE finding_id=?", (finding.finding_id,),
        ).fetchone())
        tip = self._tip(anchor or "HEAD")
        if tip.commit not in self._test_file_destinations:
            tree = style_footprint.RevisionTree(self.repo, tip.commit)
            self._test_file_destinations[tip.commit] = sibling_test_file_destinations(tree)
        return self._test_file_destinations[tip.commit].get(finding.path, SeparateItemMove())

    def _fold_test_file_group(self, findings: tuple[HeldFinding, ...]) -> tuple[FoldedTestFile, ...]:
        """Fold one rule's unclaimed findings that move into the declaring file into its whole sibling test file move."""
        if not findings:
            return ()
        lead = next((finding for finding in findings if isinstance(finding.state, Filed)), findings[0])
        destination = self._test_file_destination(lead)
        if not isinstance(destination, TestFileDestination):
            return ()
        # A finding that names another file, or no file, proposes a different change; it keeps its own row.
        findings = tuple(finding for finding in findings if moves_into_test_file_destination(finding, destination.path))
        if not findings:
            return ()
        first = next((finding for finding in findings if isinstance(finding.state, Filed)), findings[0])
        text = (f"Move the whole file {first.path} into the inline {destination.module} module "
                + f"in {destination.path}.")
        before = f"The whole test file {first.path} is a separate sibling module."
        after = (text + " Replace its external module declaration. "
                 + "Keep all items, imports, attributes and comments. Remove the sibling file.")
        anchor, = cast(tuple[str], self._connection.execute(
            "SELECT anchor_commit FROM held_findings WHERE finding_id=?", (first.finding_id,),
        ).fetchone())
        anchor = anchor or self._tip("HEAD").commit
        identity = _finding_id((first.rule, first.path, "test-file-move", destination.path, destination.module, first.rule_blob, anchor))
        existing = cast(list[tuple[str]], self._connection.execute(
            "SELECT state FROM held_findings WHERE finding_id=?", (identity,),
        ).fetchall())
        if existing and existing[0][0] not in ("unfiled", "filed"):
            return ()
        if len(findings) == 1 and first.finding_id == identity:
            return ()
        now = _now()
        proposal = str(first.state.proposal) if isinstance(first.state, Filed) else ""
        _ = self._connection.execute(
            "INSERT INTO held_findings(finding_id,rule,path,line,text,kind,before,after,rule_blob,ticket,state,"
            + "proposal,created_at,updated_at,anchor_commit) "
            + "SELECT ?,rule,path,1,?,'restructure',?,?,rule_blob,ticket,?,?,?, ?,? "
            + "FROM held_findings WHERE finding_id=? ON CONFLICT(finding_id) DO NOTHING",
            (identity, text, before, after, held_state_name(first.state), proposal, now, now, anchor, first.finding_id),
        )
        _ = self._connection.executemany(
            "UPDATE held_findings SET state='withdrawn',duplicate_of=?,built_at='',updated_at=? WHERE finding_id=?",
            [(identity, now, finding.finding_id) for finding in findings if finding.finding_id != identity],
        )
        return (FoldedTestFile(first.rule, first.path, identity, len(findings), destination.path),)

    def _unfold_plan(self) -> UnfoldPlan:
        """Find the item findings that a whole test file move holds although they do not move into its destination."""
        members: dict[str, list[HeldFinding]] = {}
        folds: dict[str, tuple[str, HeldStateName, str]] = {}
        for member_id, fold_id, rule, state, text in cast(list[tuple[str, str, str, HeldStateName, str]], self._connection.execute(
                "SELECT m.finding_id,f.finding_id,f.rule,f.state,f.text FROM held_findings m "
                + "JOIN held_findings f ON f.finding_id=m.duplicate_of WHERE m.state='withdrawn' "
                + "AND f.text LIKE 'Move the whole file %' AND f.state!='built' ORDER BY m.created_at,m.finding_id").fetchall()):
            move = WHOLE_TEST_FILE_MOVE.fullmatch(text)
            member = self._held(member_id)
            if move is not None and isinstance(member.state, Withdrawn) and member.state.by == DuplicateOf(fold_id):
                folds[fold_id] = (rule, state, move.group(1))
                members.setdefault(fold_id, []).append(member)
        restored: list[HeldFinding] = []
        withdrawn: list[str] = []
        counts: dict[str, list[int]] = {}
        for fold_id, (rule, state, destination) in folds.items():
            failing = [member for member in members[fold_id] if not moves_into_test_file_destination(member, destination)]
            count = counts.setdefault(rule, [0, 0, 0, 0])
            for member in failing:
                restored.append(member)
                count[1 if isinstance(member.state, Withdrawn) and isinstance(member.state.proposal, Path) else 0] += 1
            if len(failing) < len(members[fold_id]):
                count[2] += 1
            elif state in ("unfiled", "filed"):
                withdrawn.append(fold_id)
                count[3] += 1
        return UnfoldPlan(tuple(restored), tuple(withdrawn),
                          tuple(UnfoldedRule(rule, *count) for rule, count in sorted(counts.items())))

    def _read_unfold(self) -> UnfoldPlan:
        if self._ticket_writer is None:
            return self._unfold_plan()
        reply = json_object(_decision(self._ticket_writer, "finding-unfold"))
        counts = tuple(UnfoldedRule(text(row["rule"]), number(row["restored_unfiled"]),
                                   number(row["restored_filed"]), number(row["folds_kept"]),
                                   number(row["folds_withdrawn"]))
                       for row in map(json_object, json_list(reply["rules"])))
        return UnfoldPlan(tuple(self._held(text(identity)) for identity in json_list(reply["restored"])),
                          tuple(map(text, json_list(reply["withdrawn"]))), counts)

    def unfold_test_files(self) -> UnfoldedTestFiles:
        """Return findings to their decisions and verify all changes before the commit."""
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            plan = self._read_unfold()
            if not plan.restored and not plan.withdrawn:
                return UnfoldedTestFiles(plan.rules, "unchanged")
            now = _now()
            # The row keeps its proposal, so a finding filed before the fold returns to the same decision.
            if self._ticket_source is style_config.ReaderSource.RUST:
                self._apply_rust_ticket("unfold", {
                    "revision": self.revision(), "recorded_at": now, "withdrawn": plan.withdrawn,
                    "restored": [item.finding_id for item in plan.restored],
                })
            else:
                _ = self._connection.executemany(
                    "UPDATE held_findings SET state=CASE WHEN proposal='' THEN 'unfiled' ELSE 'filed' END,"
                    + "duplicate_of='',updated_at=? WHERE finding_id=?",
                    [(now, finding.finding_id) for finding in plan.restored])
                _ = self._connection.executemany("UPDATE held_findings SET state='withdrawn',updated_at=? WHERE finding_id=?",
                                                 [(now, fold_id) for fold_id in plan.withdrawn])
                _ = self._connection.executemany("INSERT OR REPLACE INTO fold_withdrawals VALUES (?,?)",
                                                 [(fold_id, now) for fold_id in plan.withdrawn])
            after = self._read_unfold()
            returned = tuple(self._held(finding.finding_id) for finding in plan.restored)
            if (after.restored or after.withdrawn
                    or any(not isinstance(finding.state, Filed if isinstance(original.state, Withdrawn)
                                          and isinstance(original.state.proposal, Path) else Unfiled)
                           for finding, original in zip(returned, plan.restored, strict=True))
                    or any(not isinstance(self._held(fold_id).state, Withdrawn) for fold_id in plan.withdrawn)):
                raise LedgerError("held unfold-test-files did not verify. SQLite rolled back the writes. The ledger did not change.")
        return UnfoldedTestFiles(plan.rules, "verified")

    def _rust_folds(self, writer: style_reader.TicketWriter, identity: str | None, filing: bool,
                    definitions: tuple[Rule, ...] | None = None) -> tuple[FoldedTestFile, ...]:
        families = None
        if self._rule_checkouts:
            catalog = definitions if definitions is not None else self._load_rules()
            families = {rule.rule_id: rule.family for rule in catalog}
        members = json_list(_decision(writer, "finding-fold", identity, filing, families))
        if not members:
            return ()
        plans: list[object]
        if families is None:
            plans = json_list(self._ticket_read("fold_members", members=members)["folds"])
        else:
            plans = []
            for group in members:
                query = json_object(_decision(writer, "finding-destination", group, None))
                commit = self._tip(text(query["tree"])).commit
                if commit not in self._test_file_destinations:
                    tree = style_footprint.RevisionTree(self.repo, commit)
                    self._test_file_destinations[commit] = sibling_test_file_destinations(tree)
                destination = self._test_file_destinations[commit].get(text(query["path"]))
                evidence = asdict(destination) if destination is not None else {}
                result = _decision(writer, "finding-destination", group, evidence)
                if result is not None and "head" in json_object(result):
                    evidence["head"] = self._tip("HEAD").commit
                    result = _decision(writer, "finding-destination", group, evidence)
                if result is not None:
                    row = json_object(result)
                    row["identity"] = _finding_id(tuple(map(text, json_list(row.pop("key")))))
                    plans.append(row)
        folded: list[FoldedTestFile] = []
        moves = _decision(writer, "finding-moves", plans)
        for rule_id, path, owner, plan in cast(list[tuple[str, str, str, dict[str, object]]], moves):
            self._apply_rust_ticket("fold", {**plan, "revision": self.revision(), "recorded_at": _now()})
            folded.append(FoldedTestFile(rule_id, path, text(plan["identity"]), len(json_list(plan["members"])), owner))
        return tuple(folded)

    def fold_test_files(self) -> tuple[FoldedTestFile, ...]:
        """Fold pending sibling test file moves in one transaction and retain their item rows as duplicates."""
        catalog = self._load_rules()
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            if self._ticket_writer is not None:
                return self._rust_folds(self._ticket_writer, None, False, catalog)
            definitions = {rule.rule_id: rule for rule in catalog}
            groups: dict[tuple[str, str], list[HeldFinding]] = {}
            for identity, in cast(list[tuple[str]], self._connection.execute(
                    "SELECT finding_id FROM held_findings WHERE state IN ('unfiled','filed') AND build_ticket='' "
                    + "AND path LIKE '%_tests.rs' ORDER BY created_at,finding_id").fetchall()):
                finding = self._held(identity)
                definition = definitions.get(base_rule(finding.rule))
                if definition is not None and definition.family == "modules":
                    groups.setdefault((finding.rule, finding.path), []).append(finding)
            return tuple(result for findings in groups.values() for result in self._fold_test_file_group(tuple(findings)))

    def _fold_test_file_findings(self, finding: HeldFinding, *, locked: bool = False) -> tuple[FoldedTestFile, ...]:
        """Select and fold the unclaimed group for one sibling test file finding."""
        if self._ticket_writer is not None:
            return self._rust_folds(self._ticket_writer, finding.finding_id, locked)
        if finding.path.endswith("_tests.rs") and isinstance(finding.build_ticket, NoBuildTicket):
            definitions = {rule.rule_id: rule for rule in self._load_rules()}
            definition = definitions.get(base_rule(finding.rule))
            if definition is not None and definition.family == "modules":
                identities = cast(list[tuple[str]], self._connection.execute(
                    "SELECT finding_id FROM held_findings WHERE rule=? AND path=? "
                    + "AND state IN ('unfiled','filed') AND build_ticket='' ORDER BY created_at,finding_id",
                    (finding.rule, finding.path),
                ).fetchall())
                return self._fold_test_file_group(tuple(self._held(identity) for identity, in identities))
        return ()

    def file_held(self, finding_id: str, proposal: Path) -> None:
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            if self._ticket_writer is not None:
                finding_id = style_reader.json_text(_decision(self._ticket_writer, "finding-retained", finding_id))
                finding = self._held(finding_id)
            else:
                finding = self._held(finding_id)
                if isinstance(finding.state, Withdrawn) and isinstance(finding.state.by, DuplicateOf):
                    retained = self._held(finding.state.by.finding_id)
                    if retained.text.startswith("Move the whole file "):
                        finding = retained
                        finding_id = finding.finding_id
            folded = self._fold_test_file_findings(finding, locked=True)
            if folded:
                finding_id = folded[0].finding_id
                finding = self._held(finding_id)
            if self._ticket_writer is not None:
                if not _decision(self._ticket_writer, "finding-file", finding_id, str(proposal)):
                    return
            else:
                if isinstance(finding.state, Filed) and finding.state.proposal == proposal:
                    return
                if not isinstance(finding.state, Unfiled):
                    raise LedgerError(f"{finding_id}: cannot file finding in state {held_state_name(finding.state)}")
            if self._ticket_source is style_config.ReaderSource.RUST:
                self._apply_rust_ticket("file-held", {
                    "identity": finding_id, "proposal": str(proposal), "recorded_at": _now(), "revision": self.revision(),
                })
                return
            _ = self._connection.execute("UPDATE held_findings SET state='filed',proposal=?,updated_at=? WHERE finding_id=?", (str(proposal), _now(), finding_id))

    def _withdrawal_candidates(self, definitions: Mapping[str, Rule]) -> tuple[tuple[HeldFinding, Rule], ...]:
        """Compare distinct open rule pins before hydrating changed bodies or candidates for newer judgments."""
        pins = cast(list[tuple[str, str]], self._connection.execute(
            "SELECT DISTINCT rule,rule_blob FROM held_findings WHERE state IN ('unfiled','filed') ORDER BY rule,rule_blob"
        ).fetchall())
        eligible_pins: list[tuple[str, str, Literal["changed", "manifest", "file"]]] = []
        for rule, blob in pins:
            definition = definitions.get(base_rule(rule))
            if definition is None:
                continue
            if not rule_catalog.judged_text_unchanged(blob, definition):
                eligible_pins.append((rule, blob, "changed"))
            elif definition.tier == "D" and definition.input_scope == "manifest":
                eligible_pins.append((rule, blob, "manifest"))
            else:
                eligible_pins.append((rule, blob, "file"))
        if not eligible_pins:
            return ()
        newer = (
            "SELECT 1 FROM active_judgments j WHERE j.rule=f.rule AND j.ticket!=f.ticket "
            + "AND j.verdict!='removed' AND j.recorded_at>CASE WHEN f.followed_at!='' "
            + "THEN f.updated_at ELSE f.created_at END"
        )
        rows = self._held_rows(f"""WHERE h.rowid IN (
            SELECT f.rowid FROM json_each(?) pin
            CROSS JOIN held_findings f
            LEFT JOIN tickets owner ON owner.id=f.ticket
            WHERE f.rule=json_extract(pin.value,'$[0]') AND f.rule_blob=json_extract(pin.value,'$[1]')
                AND f.state IN ('unfiled','filed')
                AND CASE json_extract(pin.value,'$[2]') WHEN 'changed' THEN 1
                    ELSE f.state='unfiled' AND COALESCE(owner.state,'') NOT IN ('assigned','checkpointed')
                        AND CASE json_extract(pin.value,'$[2]') WHEN 'manifest' THEN EXISTS ({newer})
                            ELSE EXISTS ({newer} AND j.path=f.path) END
                END
        )""", (json.dumps(eligible_pins),), order_by="h.rule,h.rule_blob,h.created_at,h.finding_id")
        return tuple((self._held_from(row), definitions[base_rule(row[1])]) for row in rows)

    def _judged_again_without(self, finding: HeldFinding, definition: Rule, tip: RepositoryTip) -> SupersedingJudgment | NotJudgedAgain:
        """The newest judgment at the cell under the finding's rule text, when another ticket recorded it after the
        finding was held (or followed), reading the cell's inputs at tip, which the holding ticket never judged there;
        for a followed finding whose holding ticket never judged its new cell, any such judgment of the inputs at tip.
        A ticket that holds the finding again takes it over, so that judgment read the changed file and did not hold
        it."""
        if self._ticket_writer is not None:
            request: dict[str, object] = {
                "id": finding.finding_id, "rule": finding.rule, "path": finding.path, "ticket": finding.ticket,
                "pin": finding.rule_blob, "current": definition.blob, "tier": definition.tier,
                "scope": definition.input_scope, "crates": tip.crate_dirs,
                "identities": {definition.blob: definition.judgment_identity},
            }
            result = _decision(self._ticket_writer, "finding-later", request)
            if result is not None and "pins" in (reply := json_object(result)):
                pins = set(map(text, json_list(reply["pins"])))
                request["identities"] = rule_catalog.historical_identities(pins | {definition.blob}, definition)
                result = _decision(self._ticket_writer, "finding-later", request)
            if result is None:
                return NotJudgedAgain()
            reply = json_object(result)
            if "pins" in reply:
                raise ChangedBeforeLock("the finding judgments changed during validation")
            cell = text(reply["cell"])
            judgment_id, verdict, _, fingerprint, commit, scope, declared, reads, blob = cast(
                tuple[int, Verdict, str, str, str, str, str, str, str], reply["row"])
        else:
            cell = _finding_cell(definition, finding.path, tip)
            created, followed, updated = cast(tuple[str, str, str], self._connection.execute(
                "SELECT created_at,followed_at,updated_at FROM held_findings WHERE finding_id=?", (finding.finding_id,)).fetchone())
            candidates = cast(list[tuple[int, Verdict, str, str, str, str, str, str, str]], self._connection.execute(
                'SELECT id,verdict,ticket,input_fingerprint,"commit",input_scope,declared_scope,read_files,rule_blob FROM active_judgments '
                + "WHERE rule=? AND path=? AND verdict!='removed' AND recorded_at>? ORDER BY recorded_at DESC,id DESC",
                (finding.rule, cell, updated if followed else created),
            ).fetchall())
            rows = [row for row in candidates if rule_catalog.judged_text_unchanged(
                row[8], definition, compared_blob=finding.rule_blob)][:1]
            holder = {fingerprint for fingerprint, blob in cast(list[tuple[str, str]], self._connection.execute(
                "SELECT input_fingerprint,rule_blob FROM active_judgments WHERE rule=? AND path=? AND ticket=?",
                (finding.rule, cell, finding.ticket),
            ).fetchall()) if rule_catalog.judged_text_unchanged(blob, definition, compared_blob=finding.rule_blob)}
            if not rows or rows[0][2] == finding.ticket:
                return NotJudgedAgain()
            judgment_id, verdict, _, fingerprint, commit, scope, declared, reads, blob = rows[0]
            # A followed finding's holding ticket judged its old file, so a judgment of its new file after the follow read
            # that file again.
            if not ((fingerprint not in holder) if holder else bool(followed)):
                return NotJudgedAgain()
        # A judgment of an older file at the cell did not read the file the finding is at now.
        judgment = Judgment(blob, fingerprint, commit, verdict, CellInputScope(scope), DeclaredInputScope(declared), _read_files(reads))
        ancestor = False
        try:
            ancestor = self._is_ancestor(commit, tip.commit)
            current = ancestor and self._judgment_inputs_match(judgment, tip, _cell_scope(definition, cell, tip), cell, definition.family)
        except GitReadFailed:
            raise
        except LedgerError:
            current = False
        if self._ticket_writer is not None:
            selected = _decision(self._ticket_writer, "finding-current", (judgment_id, verdict, blob), ancestor, current)
            if selected is None:
                return NotJudgedAgain()
            return SupersedingJudgment(*cast(tuple[int, Verdict, str], selected))
        return SupersedingJudgment(judgment_id, verdict, blob) if current else NotJudgedAgain()

    def _withdrawal_proof(self, definitions: Mapping[str, Rule]) -> dict[str, object]:
        """Read the pins and open rows in one transaction. Send all source candidates to the reader together."""
        writer = self._ticket_writer
        assert writer is not None
        nested = self._connection.in_transaction
        with nullcontext() if nested else self._connection:
            if not nested:
                _ = self._connection.execute("BEGIN")
            pins = json_object(_decision(writer, "withdrawal-pins"))
            rules = {name: {
                "blob": rule.blob, "tier": rule.tier, "input_scope": rule.input_scope, "family": rule.family,
                "surface": rule.candidates.surface if rule.candidates else None,
                "identities": rule_catalog.historical_identities({rule.blob, *map(text, json_list(pins.get(name, [])))}, rule),
            } for name, rule in definitions.items()}
            reply = json_object(_decision(writer, "withdrawal", rules, "select"))
        if reply.get("status") == "source_proof":
            checkout = _decision(writer, "rule-checkout", str(self.repo), list(map(str, self._rule_checkouts)))
            proof = self._proof_read("build", decision={"superseding": {
                "checkout": checkout, "pins": {"rules": rules}, "candidates": reply["candidates"],
            }})
            if proof["revision"] != reply["revision"] or self.revision() != reply["revision"]:
                raise ChangedBeforeLock("the ledger changed during withdrawal")
            candidates = [base_rule(text(json_list(row)[0])) for row in json_list(reply["candidates"])]
            reply = json_object(_decision(writer, "withdrawal", rules, {"checked": proof["checked"]}))
            reply["source_rules"] = candidates
            if json_object(reply["observed"])["ledger_revision"] != {"revision": proof["revision"]}:
                raise ChangedBeforeLock("the ledger changed during withdrawal")
        return reply

    def _withdrawal_rows(self, definitions: Mapping[str, Rule], reply: dict[str, object]) -> Withdrawal:
        if reply["rule_pins"] != {key: rule.blob for key, rule in definitions.items()}:
            raise ChangedBeforeLock("the rule pins changed during withdrawal")

        def reason(row: dict[str, object]) -> RuleBodyChanged | SupersedingJudgment:
            evidence = json_object(row["reason"])
            blob = text(evidence["rule_blob"])
            if evidence["kind"] == "rule_body_changed":
                return RuleBodyChanged(blob)
            if evidence["kind"] != "superseding_judgment":
                raise LedgerError("unknown withdrawal reason")
            return SupersedingJudgment(number(evidence["judgment_id"]), cast(Verdict, text(evidence["verdict"])), blob)

        removed = tuple(map(json_object, json_list(reply["withdrawn"])))
        protected = tuple(map(json_object, json_list(reply["kept"])))
        ids = tuple(text(row["finding_id"]) for row in (*removed, *protected))
        findings = self._requested_findings(ids) if ids else ()
        withdrawn = tuple(WithdrawnFinding(item, reason(row))
                          for item, row in zip(findings[:len(removed)], removed, strict=True))
        kept = tuple(KeptForBuild(item, reason(row), text(row["ticket"]))
                     for item, row in zip(findings[len(removed):], protected, strict=True))
        if json_object(reply["observed"])["ledger_revision"] != {"revision": self.revision()}:
            raise ChangedBeforeLock("the ledger changed during withdrawal")
        return Withdrawal(withdrawn, kept)

    def _superseded(self, definitions: Mapping[str, Rule]) -> Withdrawal:
        previous = self._withdrawing_superseded
        self._withdrawing_superseded = True
        try:
            return self._plan_withdrawal(definitions)
        finally:
            self._withdrawing_superseded = previous

    def _plan_withdrawal(self, definitions: Mapping[str, Rule]) -> Withdrawal:
        withdrawn: list[WithdrawnFinding] = []
        kept: list[KeptForBuild] = []
        for finding, definition in self._withdrawal_candidates(definitions):
            if not rule_catalog.judged_text_unchanged(finding.rule_blob, definition):
                reason = RuleBodyChanged(definition.blob)
                if (isinstance(finding.build_ticket, BuildTicket)
                        and self._ticket(finding.build_ticket.ticket)["state"] in ("checkpointed", "merged")):
                    kept.append(KeptForBuild(finding, reason, finding.build_ticket.ticket))
                else:
                    withdrawn.append(WithdrawnFinding(finding, reason))
                continue
            if not self._connection.execute("SELECT 1 FROM sync WHERE id=1").fetchone():
                continue
            verdict = self._judged_again_without(finding, definition, self._synced_tip())
            if isinstance(verdict, NotJudgedAgain):
                continue
            if isinstance(finding.build_ticket, BuildTicket):
                ticket = self._ticket(finding.build_ticket.ticket)
                if ticket["state"] != "dropped":
                    kept.append(KeptForBuild(finding, verdict, ticket["id"]))
                    continue
            withdrawn.append(WithdrawnFinding(finding, verdict))
        return Withdrawal(tuple(withdrawn), tuple(kept))

    def superseded_findings(self, definitions: Mapping[str, Rule]) -> Withdrawal:
        """What withdraw_superseded withdraws and keeps; it writes nothing.

        definitions maps each rule id to its current catalog rule. Only same-body findings need a synced tip;
        rule-body withdrawals require no source reading.
        """
        if self._ticket_writer is not None:
            with _rule_request.session(_requirements(self._ticket_writer)):
                return self._retry(lambda: self._withdrawal_rows(definitions, self._withdrawal_proof(definitions)))
        return self._superseded(definitions)

    def _obsolete_tickets(self, definitions: Mapping[str, Rule], withdrawal: Withdrawal) -> tuple[TicketRecord, ...]:
        """Cancel unfinished tickets with stale pins; peer rows do not create build dependencies."""
        rows = cast(list[tuple[str, str]], self._connection.execute(
            "SELECT id,rule_blobs FROM tickets WHERE state IN ('queued','assigned') ORDER BY id").fetchall())
        obsolete = {id for id, pins in rows if any(
            (definition := definitions.get(base_rule(rule))) is not None
            and not rule_catalog.judged_text_unchanged(blob, definition)
            for rule, blob in cast(dict[str, str], json.loads(pins)).items())}
        obsolete.update(item.finding.build_ticket.ticket for item in withdrawal.withdrawn
                        if isinstance(item.verdict, RuleBodyChanged) and isinstance(item.finding.build_ticket, BuildTicket))
        return tuple(self._ticket(id) for id, _ in rows if id in obsolete)

    def _rule_generation_changes(self, definitions: Mapping[str, Rule]) -> tuple[RuleGenerationChange, ...]:
        """Observed identity transitions, including restoration and catalog removal, without writing."""
        rows = cast(list[tuple[str, str, int]], self._connection.execute(
            "SELECT rule,rule_blob,generation FROM rule_generations ORDER BY rule").fetchall())
        changes: list[RuleGenerationChange] = []
        for rule, blob, generation in rows:
            definition = definitions.get(rule)
            if (definition is None and not blob) or (definition is not None and blob
                    and rule_catalog.judged_text_unchanged(blob, definition)):
                continue
            # A worker can finish a current-text read before the planner reconciles it. Preserve that
            # fresh evidence, never evidence from a previous generation of a restored body.
            judgments = cast(list[tuple[int, str]], self._connection.execute(
                f"SELECT id,rule_blob FROM active_judgments WHERE rule IN (?,?) AND {base_rule_sql('rule')}=? "
                + "AND verdict!='removed' ORDER BY id", (rule, rule + UNCOVERED_SUFFIX, rule)).fetchall())
            fresh = tuple(id for id, pin in judgments
                          if definition is not None and rule_catalog.judged_text_unchanged(pin, definition))
            changes.append(RuleGenerationChange(rule, blob, generation, definition.blob if definition is not None else "", fresh))
        return tuple(changes)

    def withdraw_superseded(self, definitions: Mapping[str, Rule]) -> Withdrawal:
        """Withdraw unfinished old-body findings and cancel obsolete tickets in one transaction.

        Checkpointed tickets and their findings keep their accepted build despite later rule changes.
        Same-body findings retain the existing newer-judgment policy, including open-build protection.
        Source proofs run before the write lock; the transaction rechecks the plan before changing rows.
        Workers judge outside this transaction. Their hold/record writes check pins and ticket state under
        their own write locks, so cancellation cannot race an old-body finding back into the ledger.
        """
        def read(reply: dict[str, object] | None) -> tuple[Withdrawal, tuple[TicketRecord, ...], tuple[RuleGenerationChange, ...]]:
            if reply is None:
                plan = self._superseded(definitions)
                return plan, self._obsolete_tickets(definitions, plan), self._rule_generation_changes(definitions)
            plan = self._withdrawal_rows(definitions, reply)
            changes: list[RuleGenerationChange] = []
            previous = json_object(reply["previous_blobs"])
            for row in map(json_object, json_list(reply["generations"])):
                rule = text(row["rule"])
                changes.append(RuleGenerationChange(rule, text(previous[rule]), number(row["generation"]),
                                                    text(row["current_blob"]), tuple(map(number, json_list(row["fresh_judgments"])))))
            return plan, (), tuple(changes)

        def policy(catalog: Mapping[str, Rule], names: set[str]) -> dict[str, object]:
            return {name: (rule.tier, rule.input_scope, rule.family)
                    for name, rule in catalog.items() if name in names}

        def attempt() -> tuple[Withdrawal, tuple[str, ...]]:
            catalog = {rule.rule_id: rule for rule in self._load_rules()} if writer is not None else {}
            reply = self._withdrawal_proof(definitions) if writer is not None else None
            plan, cancelled, generations = read(reply)
            identities = (tuple(map(text, json_list(reply["cancelled"]))) if reply is not None
                          else tuple(ticket["id"] for ticket in cancelled))
            if not plan.withdrawn and not identities and not generations:
                return plan, identities
            with self._proof_write() if reply is not None else self._write_transaction(immediate=True):
                if reply is not None:
                    if json_object(reply["observed"])["ledger_revision"] != {"revision": self.revision()}:
                        raise ChangedBeforeLock("the ledger changed during withdrawal")
                    names = set(map(text, json_list(reply.get("source_rules", []))))
                    if catalog == definitions or names:
                        current = {rule.rule_id: rule for rule in self._load_rules()}
                        if (catalog != current if catalog == definitions else policy(catalog, names) != policy(current, names)):
                            raise ChangedBeforeLock("the rules changed during withdrawal")
                elif read(None) != (plan, cancelled, generations):
                    raise ChangedBeforeLock("the findings or tickets changed while they were withdrawn; rerun")
                now = _now()
                if reply is not None:
                    owners = json_object(reply["drop_owners"])
                    for identity in identities:
                        self._check_publication_mutation(identity)
                        if identity in owners:
                            self._queue_drop_owner(identity, text(owners[identity]))
                else:
                    for ticket in cancelled:
                        self._check_publication_mutation(ticket["id"])
                        self._queue_ticket_drop(ticket)
                if self._ticket_source is style_config.ReaderSource.RUST:
                    self._apply_rust_ticket("withdraw-superseded", {
                        "revision": self.revision(), "recorded_at": now, "cancelled": identities,
                        "generations": [{"rule": change.rule, "generation": change.generation,
                                         "current_blob": change.current_blob, "fresh_judgments": change.fresh_judgments}
                                        for change in generations],
                        "withdrawn": [{"identity": item.finding.finding_id,
                                       "reason": ({"superseding_judgment": item.verdict.judgment_id}
                                                  if isinstance(item.verdict, SupersedingJudgment)
                                                  else {"rule_body_changed": item.verdict.rule_blob})}
                                      for item in plan.withdrawn],
                    })
                    return plan, identities
                # Drop obsolete tickets before withdrawing their findings in the same transaction.
                _ = self._connection.executemany("UPDATE tickets SET state='dropped',updated_at=? WHERE id=?",
                                                 [(now, ticket["id"]) for ticket in cancelled])
                _ = self._connection.executemany(
                    "UPDATE held_findings SET build_ticket='',updated_at=? WHERE build_ticket=? AND state='filed'",
                    [(now, ticket["id"]) for ticket in cancelled])
                _ = self._connection.executemany(
                    "UPDATE rule_generations SET generation=?,rule_blob=? WHERE rule=?",
                    [(change.generation + 1, change.current_blob, change.rule) for change in generations])
                _ = self._connection.executemany(
                    "UPDATE judgments SET generation=? WHERE id=?",
                    [(change.generation + 1, id) for change in generations for id in change.fresh_judgments])
                for item in plan.withdrawn:
                    judgment = item.verdict.judgment_id if isinstance(item.verdict, SupersedingJudgment) else 0
                    _ = self._connection.execute(
                        "UPDATE held_findings SET state='withdrawn',withdrawn_by=?,build_ticket='',updated_at=? WHERE finding_id=?",
                        (judgment, now, item.finding.finding_id))
                    if isinstance(item.verdict, RuleBodyChanged):
                        _ = self._connection.execute(
                            "INSERT INTO rule_body_withdrawals VALUES (?,?) ON CONFLICT(finding_id) DO UPDATE SET rule_blob=excluded.rule_blob",
                            (item.finding.finding_id, item.verdict.rule_blob))
            return plan, identities

        # Read the catalog again under the lock through the same process.
        writer = self._ticket_writer
        with _rule_request.session(_requirements(writer)) if writer is not None else nullcontext():
            plan, cancelled_ids = self._retry(attempt)
        for unit in {self._ticket(identity)["unit"] for identity in cancelled_ids}:
            self.style_counts.changed(staff.StaffId(unit))
        if self._has_berth_table("pending_ticket_drops"):
            pending = cast(list[tuple[str]], self._connection.execute(
                "SELECT ticket FROM pending_ticket_drops ORDER BY ticket").fetchall())
            for (id,) in pending:
                try:
                    self._drop_ticket_phases(self._ticket(id))
                except (OSError, ValueError, OldRecorderState, sqlite3.Error, staff.StaffRefused) as error:
                    print(f"Style ticket {id} drop stays pending. {error}", file=sys.stderr)
        return plan

    def _changed_since(self, commit: str, tip: str) -> frozenset[str]:
        if self._maintaining_findings:
            self._finding_objects.update((self._tip_group(self._tip(commit)), self._tip_group(self._tip(tip))))
        return self._tree_changes(commit, tip)

    def _tree_changes(self, commit: str, tip: str) -> frozenset[str]:
        key = (commit, tip)
        if key not in self._changed_paths:
            changed = _git(self.repo, "diff", "--no-renames", "--name-only", "-z", commit, tip)
            self._changed_paths[key] = frozenset(sys.intern(path) for path in changed.split("\0") if path)
        return self._changed_paths[key]

    def _read_reference_names(self, commit: str, names: frozenset[str]) -> None:
        """Read known reservation names together. Dynamic searches share the word index."""
        specs = ("*.rs", "*.md")
        missing = sorted(name for name in names if (commit, name, specs) not in self._named_files
                         and name.isascii() and re.fullmatch(r"\w+", name))
        if not missing:
            return
        reply = self._ticket_read("files_naming", commit=commit, files="rust_and_markdown",
                                  names=missing, word_class="ascii")
        if reply["commit"] != commit:
            raise ChangedBeforeLock("the reservation commit changed while reading names")
        groups = json_list(reply["paths"])
        if len(groups) != len(missing):
            raise LedgerError("incomplete reference search")
        for name, paths in zip(missing, groups, strict=True):
            self._named_files[(commit, name, specs)] = tuple(map(text, json_list(paths)))

    def files_naming(self, tip: str, name: str, pathspecs: tuple[str, ...] = ("*.rs",)) -> tuple[str, ...]:
        """Return the files that match the path patterns and contain the whole word."""
        key = (tip, name, pathspecs)
        if self._ticket_writer is not None:
            action, track = cast(tuple[str, bool], _decision(
                self._ticket_writer, "search-plan", name, pathspecs, self._maintaining_findings,
                key in self._named_files, self._reader_source == style_config.ReaderSource.RUST))
            if track:
                domain = self._search_domain(tip, pathspecs)
                self._finding_searches.add((domain.group, tip))
                self._finding_objects.add(domain.group)
            if action == "refill":
                return self._indexed_files_naming(self._search_domain(tip, pathspecs), tip, name, pathspecs)
            if action == "reader":
                return self._rust_files_naming(self._search_domain(tip, pathspecs), tip, name, pathspecs)
            if action == "cached":
                return self._named_files[key]
        elif self._maintaining_findings:
            domain = self._search_domain(tip, pathspecs)
            self._finding_searches.add((domain.group, tip))
            self._finding_objects.add(domain.group)
            if re.fullmatch(r"\w+", name) and pathspecs in (("*.rs",), ("*.rs", "*.md")):
                return self._indexed_files_naming(domain, tip, name, pathspecs)
        elif key in self._named_files:
            # A reservation can supply all the paths in one search.
            return self._named_files[key]
        if (self._ticket_writer is None and self._reader_source == style_config.ReaderSource.RUST
                and re.fullmatch(r"\w+", name) and pathspecs in (("*.rs",), ("*.rs", "*.md"))
                and name.isascii()):
            return self._rust_files_naming(self._search_domain(tip, pathspecs), tip, name, pathspecs)
        if key not in self._named_files:
            result = _git_grep(self.repo, "-l", "-z", "-w", "-F", "-e", name, tip, "--", *pathspecs)
            self._named_files[key] = tuple(os.fsdecode(entry).removeprefix(f"{tip}:")
                                           for entry in result.split(b"\0") if entry)
        return self._named_files[key]

    def _search_domain(self, commit: str, pathspecs: tuple[str, ...]) -> SearchDomain:
        """Build each search inventory once and store it as one object group."""
        domain = self._search_domains.get((commit, pathspecs))
        if domain is None:
            paths: dict[str, list[str]] = {}
            files, snapshot = ("custom", False)
            if self._ticket_writer is not None:
                files, snapshot = cast(tuple[str, bool], _decision(
                    self._ticket_writer, "search-domain", pathspecs, self._connection.in_transaction,
                    self._publishing_selection, self._maintaining_findings, self._follow_words is not None))
            if snapshot:
                reply = self._ticket_read("name_domain", commit=commit, files=files)
                resolved = text(reply["commit"])
                for pair in json_list(reply["paths"]):
                    path, blob = map(text, json_list(pair))
                    paths.setdefault(blob, []).append(path)
                word_class = style_reader.NameWordClass.ASCII
                for blob, words in json_object(reply["words"]).items():
                    if words is None:
                        self._reader_missing_blobs.add(blob)
                    else:
                        for word in map(text, json_list(words)):
                            self._reader_word_blobs.setdefault((word_class, word), set()).add(blob)
                    self._reader_indexed_blobs.add((word_class, blob))
            else:
                tip = self._tip(commit)
                resolved = tip.commit
                if self._ticket_writer is not None:
                    entries = [(path, entry.mode) for path, entry in tip.entries.items()]
                    for path in cast(list[str], _decision(self._ticket_writer, "search-paths", files, entries)):
                        paths.setdefault(tip.entries[path].object, []).append(path)
                else:
                    for path, entry in sorted(tip.entries.items()):
                        if entry.mode in REGULAR_FILE_MODES and any(fnmatch.fnmatchcase(path, pattern) for pattern in pathspecs):
                            paths.setdefault(entry.object, []).append(path)
            blobs = tuple(paths)
            group = (refill_findings.OBJECT_GROUP_PREFIX + "search:"
                     + input_identity((resolved, pathspecs, SEARCH_DOMAIN_VERSION)))
            domain = SearchDomain(group, blobs, frozenset(blobs), {blob: tuple(names) for blob, names in paths.items()})
            self._search_domains[(commit, pathspecs)] = domain
        if self._maintaining_findings:
            _ = self._object_group(domain.group, domain.blobs)
        return domain

    def _indexed_files_naming(self, domain: SearchDomain, commit: str, name: str,
                              pathspecs: tuple[str, ...]) -> tuple[str, ...]:
        """Share each search inventory and query word matches together."""
        # The refill reader owns the stored word index. Ticket reads must preserve its rows.
        if self._reader_source == style_config.ReaderSource.RUST:
            return self._rust_files_naming(domain, commit, name, pathspecs)
        results = self._finding_results()
        key = (commit, name, pathspecs)
        if key not in self._named_files:
            # Like git grep, a missing blob fails the search only when no other blob matches.
            missing: frozenset[str] = (frozenset() if self._judgment_objects_available((domain.group,))
                       else frozenset(blob for blob in domain.blobs if not self._judgment_objects_available((blob,))))
            locale = self._search_locale()
            if (domain.group, locale) not in results.search.indexed_domains:
                available = tuple(blob for blob in domain.blobs if blob not in missing)
                for batch in batched(available, FOLLOW_BATCH_SIZE):
                    words: dict[str, frozenset[str] | style_reader.UnreadableNames] = {}

                    def calculate(blob: str) -> frozenset[str]:
                        if self._ticket_writer is None:
                            return _git_words(self.repo, blob)
                        if not words:
                            with _reader_prerequisite():
                                words.update(style_reader.read_names(self.repo, batch, self._reader_word_class))
                        entry = words[blob]
                        return _git_words(self.repo, blob) if isinstance(entry, style_reader.UnreadableNames) else entry

                    for blob in batch:
                        results.word_index(blob, locale, lambda blob=blob: calculate(blob))
                if not missing:
                    results.search.indexed_domains.add((domain.group, locale))
            matches = results.blobs_with_word(name, locale, domain.blob_set - missing if missing else domain.blob_set)
            self._named_files[key] = self._search_matches(domain, matches, missing)
        return self._named_files[key]

    def _rust_files_naming(self, domain: SearchDomain, commit: str, name: str,
                           pathspecs: tuple[str, ...]) -> tuple[str, ...]:
        """Read each search domain in one reader request and reuse its word sets."""
        key = (commit, name, pathspecs)
        if key not in self._named_files:
            # Fixed Git searches use byte boundaries; maintained regex searches use the locale.
            word_class = self._reader_word_class if self._maintaining_findings else style_reader.NameWordClass.ASCII
            unread = tuple(blob for blob in domain.blobs if (word_class, blob) not in self._reader_indexed_blobs)
            index = self._follow_words
            batch_size = FOLLOW_BATCH_SIZE if index is not None else max(1, len(unread))
            for batch in batched(unread, batch_size):
                with _reader_prerequisite():
                    names = style_reader.read_names(self.repo, batch, word_class)
                for blob, words in names.items():
                    if isinstance(words, style_reader.UnreadableNames):
                        if words.reason == "missing_blob":
                            self._reader_missing_blobs.add(blob)
                            self._reader_indexed_blobs.add((word_class, blob))
                            continue
                        # Git can search bytes that the UTF-8 reader cannot decode.
                        words = _git_words(self.repo, blob)
                    if index is None:
                        for word in words:
                            self._reader_word_blobs.setdefault((word_class, word), set()).add(blob)
                    else:
                        _ = index.executemany("INSERT OR IGNORE INTO names VALUES (?,?,?)",
                                              ((word_class.value, word, blob) for word in words))
                    self._reader_indexed_blobs.add((word_class, blob))
            if index is None:
                matches = self._reader_word_blobs.get((word_class, name), set()) & domain.blob_set
            else:
                rows = cast(list[tuple[str]], index.execute(
                    "SELECT blob FROM names WHERE word_class=? AND word=?", (word_class.value, name)).fetchall())
                matches = {blob for (blob,) in rows if blob in domain.blob_set}
            missing = self._reader_missing_blobs & domain.blob_set
            self._named_files[key] = self._search_matches(domain, matches, missing)
        return self._named_files[key]

    def _search_matches(self, domain: SearchDomain, matches: Iterable[str], missing: Iterable[str]) -> tuple[str, ...]:
        paths = [path for blob in matches for path in domain.paths[blob]]
        if self._ticket_writer is not None:
            absent, ordered = cast(tuple[str, list[str]], _decision(self._ticket_writer, "search-matches", paths, tuple(missing)))
            if absent:
                _ = _git_bytes(self.repo, "cat-file", "blob", absent)
            return tuple(ordered)
        if missing and not paths:
            _ = _git_bytes(self.repo, "cat-file", "blob", min(missing))
        return tuple(sorted(paths))

    def _commit_file(self, commit: str, path: str) -> bytes | Folder | MissingFile:
        """What _file_at reads at a resolved commit, read once."""
        key = (commit, path)
        if self._maintaining_findings:
            blob = self._tip(commit).blobs.get(path, "")
            if blob:
                self._finding_objects.add(blob)
        if key not in self._commit_files:
            if self._follow_outcomes_only and len(self._commit_files) >= FOLLOW_BATCH_SIZE:
                self._commit_files.clear()
                self._blob_bytes.clear()
            blob = self._tip(commit).blobs.get(path, "")
            content = self._blob_bytes.get(blob) if blob else None
            if content is None:
                content = self._file_at(commit, path)
                if blob and isinstance(content, bytes):
                    self._blob_bytes[blob] = content
            self._commit_files[key] = content
        return self._commit_files[key]

    def _declared_blob(self, blob: str, source: str) -> DeclaredFile:
        """Keep compact parsing by blob until the declaration step ends."""
        parsed = self._declared_blobs.get(blob)
        if parsed is None:
            if self.reader_source == style_config.ReaderSource.RUST and blob:
                with _reader_prerequisite():
                    parsed = self.blob_facts(blob).declared_file(source)
            else:
                parsed = read_declarations(source)
            self._declared_blobs[blob] = parsed
        self._active_declarations[blob] = parsed
        return parsed

    def _declared_file(self, commit: str, path: str) -> DeclaredFile:
        """Share compact parsing across all findings in the declaration step."""
        key = (commit, path)
        if self._maintaining_findings:
            self._finding_metadata.add(key)
            blob = self._tip(commit).blobs.get(path, "")
            if blob:
                self._finding_objects.add(blob)
        parsed = self._parsed_files.get(key)
        if parsed is None:
            if self._follow_outcomes_only and len(self._parsed_files) >= FOLLOW_SOURCE_FILES:
                self._release_follow_source_files()
            blob = self._tip(commit).blobs.get(path, "")
            parsed = self._declared_blobs.get(blob)
            if parsed is None:
                content = self._commit_file(commit, path)
                parsed = self._declared_blob(blob, content.decode(errors="replace") if isinstance(content, bytes) else "")
            self._parsed_files[key] = parsed
            self._declared_files[key] = parsed.declared_items
        self._active_declarations[self._tip(commit).blobs.get(path, "")] = parsed
        return parsed

    def _prepare_follow_items(self, blobs: Iterable[str]) -> None:
        unread = tuple(dict.fromkeys(blob for blob in blobs if blob not in self._follow_items))
        if unread:
            with _reader_prerequisite():
                cached = self._follow_source_facts
                if cached is None:
                    self._follow_items.update(style_reader.read_declaration_items(self.repo, unread))
                else:
                    archives = {blob: reading for blob in unread if (reading := cached.declarations(blob)) is not None}
                    needed = tuple(blob for blob in unread if blob not in archives)
                    if needed:
                        fresh = style_reader.read_declaration_archives(self.repo, needed)
                        for blob, reading in fresh.items():
                            cached.store_declarations(blob, reading)
                        archives.update(fresh)
                    self._follow_items.update((blob, style_reader.decode_declaration_archive(reading))
                                              for blob, reading in archives.items())
            while len(self._follow_items) > FOLLOW_ITEM_FILES:
                _ = self._follow_items.popitem(last=False)

    def _release_follow_source_files(self) -> None:
        for parsed in self._active_declarations.values():
            parsed.release_source()
        self._active_declarations.clear()
        for blob in self._used_site_sources:
            self._site_sources[blob].release_parsed()
        self._used_site_sources.clear()
        self._site_sources.clear()
        self._parsed_files.clear()
        self._declared_blobs.clear()
        if self.reader_source == style_config.ReaderSource.RUST:
            self._declared_files.clear()
        self._reader_blob_facts.clear()
        self._reader_name_sites.clear()
        self._item_bodies.clear()
        self._name_sites.clear()

    def _file_items(self, commit: str, path: str) -> tuple[DeclaredItem, ...]:
        """Keep item metadata after a file scan releases its parsing indexes."""
        key = (commit, path)
        if self._maintaining_findings:
            self._finding_metadata.add(key)
        if self._follow_outcomes_only and self.reader_source == style_config.ReaderSource.RUST:
            blob = self._tip(commit).blobs.get(path)
            if blob is None:
                return ()
            if self._maintaining_findings:
                self._finding_objects.add(blob)
            self._prepare_follow_items((blob,))
            self._follow_items.move_to_end(blob)
            items = self._follow_items[blob]
            if isinstance(items, style_reader.UnreadableFact):
                raise CheckCouldNotRun(f"reader blob {blob}: {items.reason.value}")
            return items
        if key not in self._declared_files:
            blob = self._tip(commit).blobs.get(path, "")
            if self._maintaining_findings and blob and self.reader_source == style_config.ReaderSource.PYTHON:
                self._finding_objects.add(blob)
                if not self._judgment_objects_available((blob,)):
                    _ = _git_bytes(self.repo, "cat-file", "blob", blob)
                self._declared_files[key] = self._finding_results().source_fact(
                    "finding_declarations", blob, lambda: self._declared_file(commit, path).declared_items,
                    lambda source: cast(tuple[DeclaredItem, ...], self._decode_finding_proof(source)))
            else:
                self._declared_files[key] = self._declared_file(commit, path).declared_items
        elif self._maintaining_findings:
            blob = self._tip(commit).blobs.get(path, "")
            if blob:
                self._finding_objects.add(blob)
        return self._declared_files[key]

    def _source_sites(self, blob: str, source: str) -> finding_sites.SourceSites:
        return finding_sites.SourceSites(source, lambda text: self._declared_blob(blob, text))

    @contextmanager
    def _parsed_source_scope(self) -> Generator[None]:
        """Keep full parsing only for the current source work."""
        try:
            yield
        finally:
            for parsed in self._active_declarations.values():
                parsed.release_source()
            self._active_declarations.clear()
            for blob in self._used_site_sources:
                self._site_sources[blob].release_parsed()
            self._used_site_sources.clear()
            self._item_bodies.clear()
            self._name_sites.clear()
            self._outside_diffs.clear()
            style_footprint.tokenized_text.cache_clear()

    def _plain_module_links(self, commit: str, path: str) -> PlainModuleLinks | UnprovedModuleLinks:
        """Keep module links without retaining the file's word tuple."""
        key = (commit, path)
        if self._maintaining_findings:
            blob = self._tip(commit).blobs.get(path, "")
            if blob:
                self._finding_objects.add(blob)
        if self._maintaining_findings and key not in self._module_links:
            blob = self._tip(commit).blobs.get(path, "")
            if blob:
                self._finding_objects.add(blob)
                if not self._judgment_objects_available((blob,)):
                    _ = _git_bytes(self.repo, "cat-file", "blob", blob)
                self._module_links[key] = self._finding_results().source_fact(
                    "finding_module_links", blob, lambda: self._read_plain_module_links(commit, path),
                    lambda source: cast(PlainModuleLinks | UnprovedModuleLinks, self._decode_finding_proof(source)))
        return self._read_plain_module_links(commit, path)

    def _read_plain_module_links(self, commit: str, path: str) -> PlainModuleLinks | UnprovedModuleLinks:
        key = (commit, path)
        if key not in self._module_links:
            words = self._declared_file(commit, path).word_values
            attributes = style_footprint.decorated_items(words)
            if any(words[index] == "mod" and "path" in attribute for index, attribute in attributes.items()):
                self._module_links[key] = UnprovedModuleLinks()
            else:
                depth = 0
                names: list[str] = []
                for index, word in enumerate(words):
                    if word == "mod" and depth == 0 and index not in attributes and index + 2 < len(words):
                        if style_footprint.IDENTIFIER.fullmatch(words[index + 1]) and words[index + 2] == ";":
                            names.append(words[index + 1])
                    depth += (word in ("{", "(", "[")) - (word in ("}", ")", "]"))
                self._module_links[key] = PlainModuleLinks(tuple(names))
        return self._module_links[key]

    def _crate_file_modules(self, commit: str, crate: str) -> dict[str, RootedFileModule]:
        """Prove file modules through plain declarations, with one scan per crate and commit."""
        key = (commit, crate)
        if self._maintaining_findings:
            tip = self._tip(commit)
            self._finding_objects.update(blob for path, blob in tip.blobs.items()
                                         if path == str(PurePosixPath(crate) / "Cargo.toml")
                                         or path.endswith(".rs") and tip.crate(path) == crate)
        if key in self._file_modules:
            return self._file_modules[key]
        modules: dict[str, RootedFileModule] = {}
        self._file_modules[key] = modules
        tip = self._tip(commit)
        manifest = self._commit_file(commit, str(PurePosixPath(crate) / "Cargo.toml"))
        if not isinstance(manifest, bytes):
            return modules
        data = _table(tomllib.loads(manifest.decode(errors="replace")))
        bins = data.get("bin", [])
        targets = [_table(data.get("lib"))]
        if isinstance(bins, list):
            targets.extend(_table(item) for item in cast(list[object], bins))
        if any("path" in target for target in targets):
            return modules
        files = {path for path in tip.blobs if path.endswith(".rs") and tip.crate(path) == crate}
        links: dict[str, tuple[str, ...]] = {}
        for path in sorted(files):
            if not self._maintaining_findings:
                content = self._commit_file(commit, path)
                if not isinstance(content, bytes):
                    return modules
            fact = self._plain_module_links(commit, path)
            if isinstance(fact, UnprovedModuleLinks):
                return modules
            links[path] = fact.names
        src = PurePosixPath(crate) / "src"
        pending: list[tuple[str, tuple[str, ...]]] = [(str(src / name), ("crate",)) for name in ("lib.rs", "main.rs") if str(src / name) in files]
        while pending:
            path, chain = pending.pop()
            if path in modules:
                if modules[path].path != chain:
                    modules.clear()
                    return modules
                continue
            modules[path] = RootedFileModule(chain)
            file = PurePosixPath(path)
            is_root = file.parent == src and file.name in ("lib.rs", "main.rs")
            directory = file.parent if is_root or file.name == "mod.rs" else file.with_suffix("")
            for name in links[path]:
                candidates = [str(directory / (name + ".rs")), str(directory / name / "mod.rs")]
                children = [child for child in candidates if child in files and not PurePosixPath(child).is_relative_to(src / "bin")]
                if len(children) == 1:
                    pending.append((children[0], (*chain, name)))
        return modules

    def _file_module(self, commit: str, path: str) -> RootedFileModule | UnreadableFileModule:
        """Read the same proved module chain for imports and trait declarations."""
        crate = self._tip(commit).crate(path)
        return self._crate_file_modules(commit, crate).get(path, UnreadableFileModule())

    def _relative_trait_path(self, commit: str, path: str, trait: tuple[str, ...],
                             position: ImplPosition) -> ResolvedTraitPath | UnresolvedTraitPath:
        """Resolve self and super only from a file-level header's proved module chain."""
        if trait[0] not in ("self", "super"):
            return ResolvedTraitPath(trait)
        if isinstance(position, BlockScopedImpl):
            return UnresolvedTraitPath()
        module = self._file_module(commit, path)
        if isinstance(module, UnreadableFileModule):
            return UnresolvedTraitPath()
        parts = module.path
        if trait[0] == "self":
            return ResolvedTraitPath((*parts, *trait[1:]))
        index = 0
        while index < len(trait) and trait[index] == "super":
            if len(parts) == 1:
                return UnresolvedTraitPath()
            parts = parts[:-1]
            index += 1
        return ResolvedTraitPath((*parts, *trait[index:]))

    def _trait_site_position(self, commit: str, path: str, line: int, spelling: str) -> ImplPosition:
        if self._maintaining_findings:
            blob = self._tip(commit).blobs.get(path, "")
            if blob:
                self._finding_objects.add(blob)
        key = (commit, path, line, spelling)
        if key not in self._trait_positions:
            self._trait_positions[key] = self._read_trait_site_position(commit, path, line, spelling)
        return self._trait_positions[key]

    def _read_trait_site_position(self, commit: str, path: str, line: int, spelling: str) -> ImplPosition:
        """Read the qualifier's scope, or the declared item's header scope when the qualifier is absent."""
        content = self._commit_file(commit, path)
        if not isinstance(content, bytes):
            return UnprovedImplPosition()
        declared = self._declared_file(commit, path)
        words = declared.word_values
        wanted = tuple(token.value for token in declarations.source_tokens(spelling.split(";", 1)[0]))
        if not wanted:
            return UnprovedImplPosition()
        blocks: list[int] = []
        scopes: dict[tuple[int, ...], int] = {}
        for index, (word, number) in enumerate(zip(words, declared.word_lines, strict=True)):
            if number == line and words[index:index + len(wanted)] == wanted:
                scopes[tuple(blocks)] = index
            if word == "{":
                blocks.append(index)
            elif word == "}" and blocks:
                _ = blocks.pop()
        if not scopes:
            declared = self._declared_file(commit, path)
            item = declared.declaration_at(line)
            if not isinstance(item, DeclaredItem):
                return UnprovedImplPosition()
            # Several item boundaries on one line do not prove which item owns the site.
            boundaries = [other for other in declared.declared_items
                          if line in (other.first_line, other.keyword_line, other.last_line)]
            if len(boundaries) > 1 or any(other.import_position != item.import_position for other in boundaries):
                return UnprovedImplPosition()
            return item.import_position
        if len(scopes) != 1:
            return UnprovedImplPosition()
        scope, index = next(iter(scopes.items()))
        return BlockScopedImpl(index) if scope else FileLevelImpl()

    def _file_trait_imports(self, commit: str, path: str) -> FileTraitImports:
        """Read each file's import bindings and blockers once per declaration step."""
        key = (commit, path)
        if key in self._trait_imports:
            return self._trait_imports[key]
        words = self._declared_file(commit, path).word_values
        blocks: list[int] = []
        ranges: list[tuple[int, int]] = []
        enclosing: dict[int, tuple[int, ...]] = {}
        for index, word in enumerate(words):
            if word == "use":
                enclosing[index] = tuple(blocks)
            if word == "{":
                blocks.append(index)
            elif word == "}" and blocks:
                ranges.append((blocks.pop(), index))
        ranges.extend((opening, len(words)) for opening in blocks)
        imports: list[ScopedTraitImport] = []
        for item in style_footprint.use_items(words):
            use = words.index("use", item.start, item.end)
            use_blocks = enclosing.get(use, ())
            body = words[use + 1:item.end - 1]
            bindings: list[tuple[str, tuple[str, ...]]] = []
            if "as" in body:
                alias = body.index("as")
                paths = style_footprint.use_paths(body[:alias])
                if len(paths) == 1 and len(body) == alias + 2 and style_footprint.IDENTIFIER.fullmatch(body[alias + 1]):
                    bindings.append((body[alias + 1], paths[0]))
            else:
                bindings.extend((imported[-1], imported) for imported in item.paths)
            supported = bool(bindings) and not item.attributed and not use_blocks and words[item.start] == "use"
            blocked: set[str] = set()
            if not supported:
                blocked.update(name for name, _ in bindings)
                if not bindings:
                    blocked.update(word for word in body if style_footprint.IDENTIFIER.fullmatch(word))
            imports.append(ScopedTraitImport(use_blocks, tuple(bindings) if supported else (), frozenset(blocked), "*" in body))
        fact = FileTraitImports(tuple(imports), tuple(sorted(ranges)))
        self._trait_imports[key] = fact
        return fact

    def _trait_import_path(self, commit: str, path: str, trait: tuple[str, ...],
                           position: ImplPosition) -> ResolvedTraitPath | UnresolvedTraitPath:
        """Resolve paths from compact import facts in the header's lexical scope."""
        if isinstance(position, UnprovedImplPosition):
            return UnresolvedTraitPath()
        fact = self._file_trait_imports(commit, path)
        header_blocks = (tuple(start for start, end in fact.blocks if start < position.header_word <= end)
                         if isinstance(position, BlockScopedImpl) else ())
        imports: dict[str, list[tuple[str, ...]]] = {}
        blocked: set[str] = set()
        glob = False
        for item in fact.imports:
            if item.scope and (len(item.scope) > len(header_blocks) or header_blocks[:len(item.scope)] != item.scope):
                continue
            blocked.update(item.blocked)
            glob = glob or item.glob
            for name, imported in item.bindings:
                imports.setdefault(name, []).append(imported)
        seen: set[tuple[str, str]] = set()
        # A binding must not expand twice, even when each expansion grows the path.
        while len(seen) < 32:
            relative = self._relative_trait_path(commit, path, trait, position)
            if isinstance(relative, UnresolvedTraitPath):
                return relative
            trait = relative.path
            if glob or trait[0] in blocked or trait[-1] in blocked:
                return UnresolvedTraitPath()
            candidates = imports.get(trait[0], [])
            if not candidates:
                return ResolvedTraitPath(trait)
            binding = (path, trait[0])
            if len(candidates) != 1 or binding in seen:
                return UnresolvedTraitPath()
            seen.add(binding)
            trait = (*candidates[0], *trait[1:])
        return UnresolvedTraitPath()

    def _trait_module(self, commit: str, path: str, trait: tuple[str, ...]) -> ResolvedTraitModule | UnresolvedTraitModule:
        """Resolve only declared module traits; a missing or ambiguous declaration proves nothing."""
        tip = self._tip(commit)
        crate = tip.crate(path)
        homes = [candidate for candidate in self.files_naming(commit, trait[-1])
                 if candidate in tip.rust_files and tip.crate(candidate) == crate
                 for item in self._file_items(commit, candidate)
                 if item.declaration.keyword == "trait" and item.declaration.name == trait[-1]
                 and not isinstance(item.declaration.owner, ImplOrTraitItem)]
        modules: dict[str, str] = {}
        for candidate in (*homes, path):
            module = self._file_module(commit, candidate)
            if isinstance(module, RootedFileModule):
                modules[candidate] = "::".join(module.path)
        if len(trait) == 1:
            local = [home for home in homes if home in modules and modules[home] == modules.get(path)]
            choices = local if local else homes
        else:
            if trait[0] in ("self", "super"):
                return UnresolvedTraitModule()
            module = "::".join(trait[:-1] if trait[0] == "crate" else ("crate", *trait[:-1]))
            choices = [home for home in homes if modules.get(home) == module]
        return (ResolvedTraitModule(modules[choices[0]], len(homes))
                if len(choices) == 1 and choices[0] in modules else UnresolvedTraitModule())

    def _trait_identity(self, left: TraitMembership, left_commit: str, left_path: str,
                        right: TraitMembership, right_commit: str, right_path: str) -> TraitIdentity:
        """Prove trait equality or difference; missing name evidence keeps the finding."""
        if isinstance(left, UnreadableImplementedTrait) or isinstance(right, UnreadableImplementedTrait):
            return TraitIdentity.UNCERTAIN
        if isinstance(left, NoImplementedTrait) or isinstance(right, NoImplementedTrait):
            return TraitIdentity.SAME if left == right else TraitIdentity.DIFFERENT
        left_import = self._trait_import_path(left_commit, left_path, left.path, left.position)
        right_import = self._trait_import_path(right_commit, right_path, right.path, right.position)
        if isinstance(left_import, UnresolvedTraitPath) or isinstance(right_import, UnresolvedTraitPath):
            return TraitIdentity.UNCERTAIN
        left_words, right_words = left_import.path, right_import.path
        if left.arguments != right.arguments or left_words[-1] != right_words[-1]:
            return TraitIdentity.DIFFERENT
        if left_words == right_words:
            return TraitIdentity.SAME
        left_home = self._trait_module(left_commit, left_path, left_words)
        right_home = self._trait_module(right_commit, right_path, right_words)
        if isinstance(left_home, ResolvedTraitModule) and isinstance(right_home, ResolvedTraitModule):
            if left_home.module != right_home.module:
                return TraitIdentity.DIFFERENT
            if left_home.declarations == right_home.declarations == 1:
                return TraitIdentity.SAME
        return TraitIdentity.UNCERTAIN

    def _trait_rename_identity(self, membership: ImplementedTrait, commit: str, path: str,
                               built: BuiltRename, qualifier: tuple[str, ...]) -> TraitIdentity:
        """Prove what the qualifier names at the built finding's own site and commit."""
        resolved = self._trait_import_path(built.before_commit, built.before_path, qualifier, built.before_position)
        if isinstance(resolved, UnresolvedTraitPath):
            return TraitIdentity.UNCERTAIN
        candidate = resolved.path
        if commit == built.before_commit and path == built.before_path:
            return self._trait_identity(membership, commit, path,
                                        ImplementedTrait(candidate, membership.arguments, built.before_position), commit, path)
        if len(candidate) == 1:
            home = self._trait_module(built.before_commit, built.before_path, candidate)
            if isinstance(home, UnresolvedTraitModule):
                return TraitIdentity.UNCERTAIN
            candidate = (*home.module.split("::"), candidate[-1])
        return self._trait_identity(membership, commit, path,
                                    ImplementedTrait(candidate, membership.arguments, built.before_position), built.before_commit, built.before_path)

    def _matches_declaration(self, item: DeclaredItem, declaration: Declaration, requirement: TraitRequirement,
                             commit: str, path: str) -> TraitIdentity:
        if item.declaration != declaration:
            return TraitIdentity.DIFFERENT
        if isinstance(requirement, UnrestrictedTraitMembership):
            return TraitIdentity.SAME
        return self._trait_identity(requirement.implemented_trait, requirement.commit, requirement.path,
                                    item.implemented_trait, commit, path)

    def _matching_items(self, finding: HeldFinding, declaration: Declaration, requirement: TraitRequirement,
                        commit: str, path: str) -> tuple[DeclaredItem, ...] | TraitIdentityUncertain:
        matches: list[DeclaredItem] = []
        for item in self._file_items(commit, path):
            identity = self._matches_declaration(item, declaration, requirement, commit, path)
            if identity == TraitIdentity.UNCERTAIN:
                return TraitIdentityUncertain(finding, declaration)
            if identity == TraitIdentity.SAME:
                matches.append(item)
        return tuple(matches)

    def _outside_mapping(self, read: str, tip: str, path: str, line: int) -> declarations.MappedSite:
        key = (read, tip, path, path)
        new = self._declared_file(tip, path)
        if key not in self._outside_diffs:
            self._outside_diffs[key] = _git(self.repo, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames",
                                            "--diff-algorithm=myers", "--no-indent-heuristic", "--unified=0", read, tip, "--", path)
        return declarations.mapped_site(self._outside_diffs[key], path, line, new)

    def _crate_declares(self, tip: RepositoryTip, crate: str, name: str) -> bool:
        key = (tip.commit, crate, name)
        if key not in self._crate_names:
            paths = (path for path in tip.rust_files if tip.crate(path) == crate)
            if self._follow_outcomes_only and self.reader_source == style_config.ReaderSource.RUST:
                for batch in batched(paths, FOLLOW_BATCH_SIZE):
                    self._prepare_follow_items(tip.blobs[path] for path in batch
                                               if tip.blobs[path] not in self._follow_names_by_blob)
                    if any(name in self._follow_declaration_names(tip, path) for path in batch):
                        self._crate_names[key] = True
                        break
                else:
                    self._crate_names[key] = False
            else:
                self._crate_names[key] = any(item.declaration.name == name
                                             for path in paths for item in self._file_items(tip.commit, path))
        return self._crate_names[key]

    def _follow_declaration_names(self, tip: RepositoryTip, path: str) -> frozenset[str]:
        blob = tip.blobs[path]
        if self._maintaining_findings:
            self._finding_objects.add(blob)
            self._finding_metadata.add((tip.commit, path))
        if blob not in self._follow_names_by_blob:
            self._follow_names_by_blob[blob] = frozenset(item.declaration.name for item in self._file_items(tip.commit, path))
        return self._follow_names_by_blob[blob]

    def _outside_body_check(self, read: str, old_path: str, old: DeclaredItem, commit: str, path: str,
                            item: DeclaredItem, immutable: tuple[str, int, str, int] | None = None
                            ) -> tuple[int, int, tuple[OutsideFailure, ...]]:
        if self._maintaining_findings and immutable is not None:
            self._finding_objects.update((immutable[0], immutable[2]))
            self._finding_metadata.update(((read, old_path), (commit, path)))
        key = (read, old_path, commit, old, path, item)
        if key not in self._outside_bodies:
            if self._follow_outcomes_only and len(self._outside_bodies) >= FOLLOW_BODY_CHECKS:
                self._outside_bodies.clear()
            self._outside_bodies[key] = self._compare_outside_bodies(read, old_path, old, commit, path, item, immutable)
        return self._outside_bodies[key]

    def _compare_outside_bodies(self, read: str, old_path: str, old: DeclaredItem, commit: str, path: str,
                                item: DeclaredItem, immutable: tuple[str, int, str, int] | None
                                ) -> tuple[int, int, tuple[OutsideFailure, ...]]:
        if immutable is None:
            old_body = self._item_body(read, old_path, old)
            body = self._item_body(commit, path, item)
        else:
            old_body = self._follow_item_body((immutable[0], immutable[1]), read, old_path, old)
            body = self._follow_item_body((immutable[2], immutable[3]), commit, path, item)
        count = len(old_body.lines) if isinstance(old_body, declarations.ReadableBody) else 0
        if (not count or not isinstance(old_body, declarations.ReadableBody)
                or not isinstance(body, declarations.ReadableBody) or not body.lines):
            return 0, count, (OutsideFailure.BODY_UNREADABLE,)
        unchanged = declarations.preserved_body(self._old_name_sites(read, old_path, old, old_body), body,
                                                item.declaration.name)
        return unchanged, count, (OutsideFailure.BODY_FAILED,) if 2 * unchanged < count else ()

    def _old_name_sites(self, commit: str, path: str, item: DeclaredItem,
                        body: declarations.ReadableBody) -> declarations.NameSites | declarations.UnreadableBody:
        """An old body is tokenized once for every candidate it is compared with."""
        key = (commit, path, item)
        if key not in self._name_sites:
            if self.reader_source == style_config.ReaderSource.RUST:
                blob = self._tip(commit).blobs[path]
                file = self._declared_file(commit, path)
                if self._follow_outcomes_only:
                    with _reader_prerequisite():
                        self._name_sites[key] = self.blob_facts(blob).name_site(file, file.declared_items.index(item), body)
                else:
                    if blob not in self._reader_name_sites:
                        with _reader_prerequisite():
                            self._reader_name_sites[blob] = self.blob_facts(blob).name_sites(file)
                    self._name_sites[key] = self._reader_name_sites[blob][file.declared_items.index(item)]
            else:
                self._name_sites[key] = declarations.name_sites(body, item.declaration.name)
        return self._name_sites[key]

    def _item_body(self, commit: str, path: str, item: DeclaredItem) -> declarations.ReadableBody | declarations.UnreadableBody:
        """An immutable item's body is shared by every candidate comparison."""
        key = (commit, path, item)
        if key not in self._item_bodies:
            self._item_bodies[key] = declarations.item_body(self._declared_file(commit, path), item)
        return self._item_bodies[key]

    def _follow_item_body(self, key: tuple[str, int], commit: str, path: str,
                          item: DeclaredItem) -> declarations.ReadableBody | declarations.UnreadableBody:
        if key in self._follow_bodies:
            self._follow_bodies.move_to_end(key)
            return self._follow_bodies[key][0]
        cached = self._follow_source_facts
        assert cached is not None
        body = cached.body(key)
        if body is None:
            body = self._item_body(commit, path, item)
            cached.store_body(key, body)
        size = sys.getsizeof(body) + 256
        if isinstance(body, declarations.ReadableBody):
            size += sys.getsizeof(body.lines) + sum(map(sys.getsizeof, body.lines))
        if size <= cached.memory_budget:
            while self._follow_body_bytes + size > cached.memory_budget:
                _, (_, removed) = self._follow_bodies.popitem(last=False)
                self._follow_body_bytes -= removed
            self._follow_bodies[key] = (body, size)
            self._follow_body_bytes += size
        return body

    def _file_extern_names(self, commit: str, path: str) -> frozenset[str] | UnresolvedTypeArguments:
        """Keep each file's extern names for every argument comparison in the step."""
        key = (commit, path)
        if key in self._extern_file_names:
            return self._extern_file_names[key]
        if not isinstance(self._commit_file(commit, path), bytes):
            self._extern_file_names[key] = UnresolvedTypeArguments()
            return self._extern_file_names[key]
        names: set[str] = set()
        tokens = self._declared_file(commit, path).word_values
        attribute_ends = {end for _, end in style_footprint.attribute_spans(tokens)}
        depth = 0
        for cursor, token in enumerate(tokens):
            if tokens[cursor:cursor + 2] == ("extern", "crate"):
                end = next((stop for stop in range(cursor + 2, len(tokens)) if tokens[stop] == ";"), len(tokens))
                body = tokens[cursor + 2:end]
                match body:
                    case (crate_name,):
                        name = crate_name
                    case (crate_name, "as", name):
                        pass
                    case _:
                        self._extern_file_names[key] = UnresolvedTypeArguments()
                        return self._extern_file_names[key]
                start = cursor - 1 if cursor and tokens[cursor - 1] == "pub" else cursor
                if (depth or start in attribute_ends or start > 0 and tokens[start - 1] not in (";", "}")
                        or end == len(tokens)
                        or not all(style_footprint.IDENTIFIER.fullmatch(part) for part in (crate_name, name))):
                    self._extern_file_names[key] = UnresolvedTypeArguments()
                    return self._extern_file_names[key]
                names.update((crate_name, name))
            depth += (token in ("{", "(", "[")) - (token in ("}", ")", "]"))
        self._extern_file_names[key] = frozenset(names)
        return self._extern_file_names[key]

    def _outside_extern_names(self, commit: str, path: str) -> frozenset[str] | UnresolvedTypeArguments:
        """Combine compact extern facts from the file and its crate roots."""
        key = (commit, path)
        if key not in self._extern_names:
            tip = self._tip(commit)
            crate = PurePosixPath(tip.crate(path))
            files = {path, *(str(crate / "src" / root) for root in ("lib.rs", "main.rs"))}
            names: set[str] = set()
            for file in sorted(files & tip.blobs.keys()):
                fact = self._file_extern_names(commit, file)
                if isinstance(fact, UnresolvedTypeArguments):
                    self._extern_names[key] = fact
                    return fact
                names.update(fact)
            self._extern_names[key] = frozenset(names)
        return self._extern_names[key]

    def _conditional_type_header(self, commit: str, path: str, item: DeclaredItem) -> bool:
        key = (commit, path, item)
        if key not in self._type_header_conditions:
            declared = self._declared_file(commit, path)
            header = tuple(token.value for token in declarations.source_tokens("\n".join(
                declared.source_lines[item.first_line - 1:item.keyword_line])))
            self._type_header_conditions[key] = any(
                header[span[0] + 2:span[0] + 3] in (("cfg",), ("cfg_attr",))
                for span in style_footprint.attribute_spans(header))
        return self._type_header_conditions[key]

    def _outside_type_arguments(self, commit: str, path: str, arguments: tuple[str, ...],
                                position: ImplPosition, contexts: tuple[tuple[str, str], ...],
                                ) -> ResolvedTypeArguments | UnresolvedTypeArguments:
        """Resolve argument paths with the header's imports; unsupported arguments grant no owner proof."""
        words: list[str] = []
        index = 0
        primitives = {"bool", "char", "str", "u8", "u16", "u32", "u64", "u128", "usize",
                      "i8", "i16", "i32", "i64", "i128", "isize", "f32", "f64"}
        while index < len(arguments):
            word = arguments[index]
            if word in ("<", ">", ","):
                words.append(word)
                index += 1
                continue
            if not style_footprint.IDENTIFIER.fullmatch(word):
                return UnresolvedTypeArguments()
            parts = [word]
            index += 1
            while index + 1 < len(arguments) and arguments[index] == "::":
                if not style_footprint.IDENTIFIER.fullmatch(arguments[index + 1]):
                    return UnresolvedTypeArguments()
                parts.append(arguments[index + 1])
                index += 2
            resolved = self._trait_import_path(commit, path, tuple(parts), position)
            if isinstance(resolved, UnresolvedTraitPath):
                return UnresolvedTypeArguments()
            rooted = resolved.path
            if rooted == (word,) and word in primitives:
                words.append(word)
                continue
            if rooted[0] != "crate":
                for revision, file in contexts:
                    extern_names = self._outside_extern_names(revision, file)
                    if isinstance(extern_names, UnresolvedTypeArguments) or word in extern_names or rooted[0] in extern_names:
                        return UnresolvedTypeArguments()
                module = self._file_module(commit, path)
                if not isinstance(position, FileLevelImpl) or isinstance(module, UnreadableFileModule):
                    return UnresolvedTypeArguments()
                declared = self._declared_file(commit, path)
                local = [item for item in declared.declared_items
                         if item.declaration.name == rooted[0]
                         and item.declaration.keyword in ("mod", "struct", "enum", "union", "type")
                         and isinstance(item.import_position, FileLevelImpl)]
                if len(local) > 1:
                    return UnresolvedTypeArguments()
                for item in local:
                    if self._conditional_type_header(commit, path, item):
                        return UnresolvedTypeArguments()
                # Only a proved local root receives the file module; other paths stay external.
                if local:
                    rooted = (*module.path, *rooted)
                elif len(rooted) == 1:
                    return UnresolvedTypeArguments()
            for part in rooted:
                words.extend((part, "::"))
            _ = words.pop()
        return ResolvedTypeArguments(tuple(words))

    def _outside_type_identity(self, left: DeclaredItem, read: str, source: str,
                               right: DeclaredItem, commit: str, destination: str) -> TraitIdentity:
        """Prove the complete implementing type, without reducing paths to their last name."""
        before, after = left.implemented_type, right.implemented_type
        if isinstance(before, declarations.UnreadableImplementedType) or isinstance(after, declarations.UnreadableImplementedType):
            return TraitIdentity.UNCERTAIN
        if isinstance(before, declarations.NoImplementedType) or isinstance(after, declarations.NoImplementedType):
            return TraitIdentity.SAME if before == after else TraitIdentity.DIFFERENT
        first = self._trait_import_path(read, source, before.path, before.position)
        second = self._trait_import_path(commit, destination, after.path, after.position)
        if isinstance(first, UnresolvedTraitPath) or isinstance(second, UnresolvedTraitPath):
            return TraitIdentity.UNCERTAIN
        contexts = ((read, source), (read, destination), (commit, source), (commit, destination))
        before_arguments = self._outside_type_arguments(read, source, before.arguments, before.position, contexts)
        after_arguments = self._outside_type_arguments(commit, destination, after.arguments, after.position, contexts)
        if isinstance(before_arguments, UnresolvedTypeArguments) or isinstance(after_arguments, UnresolvedTypeArguments):
            return TraitIdentity.UNCERTAIN
        if before_arguments != after_arguments:
            return TraitIdentity.DIFFERENT
        if first.path[0] == second.path[0] == "crate":
            return TraitIdentity.SAME if first.path == second.path else TraitIdentity.DIFFERENT
        first_module, second_module = self._file_module(read, source), self._file_module(commit, destination)
        if isinstance(first_module, UnreadableFileModule) or isinstance(second_module, UnreadableFileModule):
            return TraitIdentity.UNCERTAIN
        if not isinstance(before.position, FileLevelImpl) or not isinstance(after.position, FileLevelImpl):
            return TraitIdentity.UNCERTAIN
        first_path = first.path if first.path[0] == "crate" else (*first_module.path, *first.path)
        second_path = second.path if second.path[0] == "crate" else (*second_module.path, *second.path)
        return TraitIdentity.SAME if first_path == second_path else TraitIdentity.DIFFERENT

    def _outside_search(self, finding: HeldFinding, read: str, old_file: DeclaredFile, old: DeclaredItem,
                        tip: RepositoryTip, changed: frozenset[str], *, line: int, target: Declaration,
                        ) -> OutsideRenameProven | OutsideRenameNotProven:
        """Prove one item rename without a ledger pair; every refused search retains its evidence."""
        mapped = self._outside_mapping(read, tip.commit, finding.path, line)
        crate = tip.crate(finding.path)
        if self._crate_declares(tip, crate, old.declaration.name):
            return OutsideRenameNotProven(mapped, NoOutsideCandidates(), (OutsideFailure.OLD_NAME_PRESENT,))
        examined: list[OutsideCandidate] = []
        passing: list[tuple[str, DeclaredItem]] = []
        requirement = _trait_requirement(old, read, finding.path)
        source = ((self._tip(read).blobs[finding.path], old_file.declared_items.index(old))
                  if self._follow_words is not None and self.reader_source == style_config.ReaderSource.RUST else None)
        for path in sorted(set(tip.rust_files) & changed):
            if tip.crate(path) != crate:
                continue
            prior: set[Declaration] | None = None
            for number, item in enumerate(self._file_items(tip.commit, path)):
                if item.declaration.keyword != target.keyword:
                    continue
                if item.declaration.owner not in (target.owner, old.declaration.owner):
                    continue
                if item.declaration.name == old.declaration.name:
                    continue
                checks: list[OutsideFailure] = []
                if item.declaration.owner != target.owner:
                    checks.append(OutsideFailure.WRONG_OWNER)
                if not checks and target.owner == old.declaration.owner:
                    owner_identity = self._outside_type_identity(old, read, finding.path, item, tip.commit, path)
                    if owner_identity != TraitIdentity.SAME:
                        checks.append(OutsideFailure.WRONG_OWNER)
                if not checks:
                    identity = self._matches_declaration(item, replace(target, name=item.declaration.name),
                                                         requirement, tip.commit, path)
                    if identity == TraitIdentity.UNCERTAIN:
                        checks.append(OutsideFailure.TRAIT_UNCERTAIN)
                    elif identity == TraitIdentity.DIFFERENT:
                        checks.append(OutsideFailure.WRONG_OWNER)
                if prior is None:
                    prior = {other.declaration for other in self._file_items(read, path)}
                if item.declaration in prior:
                    checks.append(OutsideFailure.NOT_GAINED)
                immutable = (*source, tip.blobs[path], number) if source is not None else None
                unchanged, count, body_checks = self._outside_body_check(read, finding.path, old, tip.commit, path, item,
                                                                       immutable)
                checks.extend(body_checks)
                examined.append(OutsideCandidate(path, item.declaration, item.keyword_line, unchanged, count, tuple(checks)))
                if not checks:
                    passing.append((path, item))
        examined.sort(key=lambda item: (item.path, item.declaration.keyword, item.declaration.name, item.line))
        candidates: NoOutsideCandidates | OutsideCandidates = (OutsideCandidates(tuple(examined)) if examined
                                                               else NoOutsideCandidates())
        paths = {entry[0] for entry in passing}
        if len(paths) > 1:
            return OutsideRenameNotProven(mapped, candidates, (OutsideFailure.SEVERAL_FILES,))
        if len(passing) > 1:
            return OutsideRenameNotProven(mapped, candidates, (OutsideFailure.AMBIGUOUS_ITEMS,))
        if not passing:
            failures = tuple(dict.fromkeys(check for candidate in examined for check in candidate.checks))
            return OutsideRenameNotProven(mapped, candidates, (OutsideFailure.NO_PASSING_FILES, *failures))
        path, item = passing[0]
        proof: MappedSiteProof | GainedFileProof
        if path == finding.path:
            if (not isinstance(mapped, declarations.MappedDeclaration) or mapped.declaration != item.declaration
                    or not item.first_line <= mapped.line <= item.last_line):
                return OutsideRenameNotProven(mapped, candidates, (OutsideFailure.UNMAPPED,))
            proof = MappedSiteProof(mapped)
        else:
            proof = GainedFileProof(path, item.declaration)
        destination = self._declared_file(tip.commit, path)
        key = (read, tip.commit, finding.path, path)
        if key not in self._outside_diffs:
            self._outside_diffs[key] = declarations.source_diff("\n".join(old_file.source_lines) + "\n",
                                                               "\n".join(destination.source_lines) + "\n")
        located = declarations.mapped_site(self._outside_diffs[key], path, line, destination)
        site_line = moved_site_line(old_file, line, old, destination, item)
        if (isinstance(located, declarations.MappedDeclaration) and located.declaration == item.declaration
                and item.first_line <= located.line <= item.last_line):
            site_line = located.line
        return OutsideRenameProven(item.declaration, path, site_line, proof)

    def _outside_refusal_evidence(self, finding: HeldFinding, read: str, old_file: DeclaredFile, old: DeclaredItem,
                                  tip: RepositoryTip, changed: frozenset[str],
                                  ) -> OutsideRenameNotProven:
        evidence = self._outside_rename(finding, read, old_file, old, tip, changed)
        if isinstance(evidence, OutsideRenameNotProven):
            return evidence
        return OutsideRenameNotProven(self._outside_mapping(read, tip.commit, finding.path, finding.line),
                                     NoOutsideCandidates(), (OutsideFailure.UNMAPPED,))

    def _outside_trait_rename(self, finding: HeldFinding, read: str, old_file: DeclaredFile, old: DeclaredItem,
                               tip: RepositoryTip, changed: frozenset[str],
                               ) -> OutsideRenameProven | OutsideRenameNotProven:
        """Prove the implemented trait's rename before an unchanged member inherits it."""
        membership = old.implemented_trait
        mapped = self._outside_mapping(read, tip.commit, finding.path, finding.line)
        failed = OutsideRenameNotProven(mapped, NoOutsideCandidates(), (OutsideFailure.CHILD_UNPROVED,))
        if not isinstance(membership, ImplementedTrait):
            return failed
        crate = tip.crate(finding.path)
        owners = [(path, item) for path in self.files_naming(read, membership.path[-1])
                  if self._tip(read).crate(path) == crate
                  for item in self._file_items(read, path)
                  if item.declaration.keyword == "trait" and item.declaration.name == membership.path[-1]
                  and self._trait_identity(membership, read, finding.path,
                                           ImplementedTrait((item.declaration.name,), membership.arguments, item.import_position),
                                           read, path) == TraitIdentity.SAME]
        if len(owners) != 1:
            return failed
        owner_path, owner = owners[0]
        owner_file = self._declared_file(read, owner_path)
        proof = self._outside_search(replace(finding, path=owner_path), read, owner_file, owner, tip, changed,
                                     line=owner.keyword_line, target=owner.declaration)
        if isinstance(proof, OutsideRenameNotProven):
            return proof
        destination = self._declared_file(tip.commit, proof.path)
        renamed_owner = [item for item in destination.declared_items if item.declaration == proof.declaration]
        if len(renamed_owner) != 1:
            return failed
        trait = ImplementedTrait((proof.declaration.name,), membership.arguments, renamed_owner[0].import_position)
        children = [(path, item) for path in sorted(set(tip.rust_files) & changed) if tip.crate(path) == crate
                    for item in self._file_items(tip.commit, path)
                    if item.declaration == old.declaration
                    and self._outside_type_identity(old, read, finding.path, item, tip.commit, path) == TraitIdentity.SAME
                    and self._trait_identity(trait, tip.commit, proof.path, item.implemented_trait,
                                             tip.commit, path) == TraitIdentity.SAME]
        if len(children) != 1:
            return failed
        path, child = children[0]
        return OutsideRenameProven(child.declaration, path,
                                   moved_site_line(old_file, finding.line, old, self._declared_file(tip.commit, path), child),
                                   proof.proof)

    def _outside_owner_rename(self, finding: HeldFinding, read: str, old_file: DeclaredFile, old: DeclaredItem,
                        tip: RepositoryTip, changed: frozenset[str],
                        ) -> OutsideRenameProven | OutsideRenameNotProven:
        """A child follows only inside its proved renamed owner, with its own binding retained."""
        declaration = old.declaration
        if (isinstance(old.implemented_trait, ImplementedTrait)
                and not self._crate_declares(tip, tip.crate(finding.path), old.implemented_trait.path[-1])):
            return self._outside_trait_rename(finding, read, old_file, old, tip, changed)
        owner: DeclaredItem | declarations.NoDeclarationAtLine = declarations.NoDeclarationAtLine()
        if isinstance(declaration.owner, ImplOrTraitItem):
            owners = [item for item in old_file.declared_items
                      if item.declaration.name == declaration.owner.name
                      and item.declaration.keyword in ("struct", "enum", "union", "trait")]
            if len(owners) == 1 and not self._crate_declares(tip, tip.crate(finding.path), declaration.owner.name):
                owner = owners[0]
        if not isinstance(owner, DeclaredItem):
            parent = declarations.lexical_parent(old_file, old)
            if isinstance(parent, DeclaredItem) and parent.declaration.keyword == "fn":
                owner = parent
        if isinstance(owner, DeclaredItem):
            proof = self._outside_search(finding, read, old_file, owner, tip, changed, line=owner.keyword_line, target=owner.declaration)
            if isinstance(proof, OutsideRenameNotProven):
                return proof
            destination = self._declared_file(tip.commit, proof.path)
            expected = replace(declaration, owner=ImplOrTraitItem(proof.declaration.name))
            required_type = old.implemented_type
            owner_items = [item for item in destination.declared_items if item.declaration == proof.declaration]
            if isinstance(required_type, declarations.ImplementedType) and len(owner_items) == 1:
                required_type = declarations.ImplementedType((proof.declaration.name,), required_type.arguments,
                                                            owner_items[0].import_position)
            required_member = replace(old, implemented_type=required_type)
            children = [item for item in destination.declared_items if item.declaration == expected
                        and self._outside_type_identity(required_member, tip.commit, proof.path,
                                                        item, tip.commit, proof.path) == TraitIdentity.SAME]
            if len(children) == 1:
                child = children[0]
                identity = self._trait_identity(old.implemented_trait, read, finding.path,
                                                child.implemented_trait, tip.commit, proof.path)
                if identity == TraitIdentity.SAME:
                    return OutsideRenameProven(child.declaration, proof.path,
                                               moved_site_line(old_file, finding.line, old, destination, child), proof.proof)
            if not children:
                child_proof = self._outside_search(finding, read, old_file, old, tip, changed,
                                                   line=finding.line, target=expected)
                if isinstance(child_proof, OutsideRenameProven) and child_proof.path == proof.path:
                    candidates = [item for item in destination.declared_items if item.declaration == child_proof.declaration]
                    if (len(candidates) == 1 and self._outside_type_identity(
                            required_member, tip.commit, proof.path, candidates[0], tip.commit, proof.path) == TraitIdentity.SAME):
                        return child_proof
                if isinstance(child_proof, OutsideRenameNotProven):
                    return child_proof
            return OutsideRenameNotProven(self._outside_mapping(read, tip.commit, finding.path, finding.line),
                                         NoOutsideCandidates(), (OutsideFailure.CHILD_UNPROVED,))
        proof = self._outside_search(finding, read, old_file, old, tip, changed, line=finding.line, target=declaration)
        if isinstance(proof, OutsideRenameNotProven):
            return proof
        return proof

    def _outside_rename(self, finding: HeldFinding, read: str, old_file: DeclaredFile, old: DeclaredItem,
                        tip: RepositoryTip, changed: frozenset[str],
                        ) -> OutsideRenameProven | OutsideRenameNotProven:
        """An owner proof carries only its own header or a proved retained child site."""
        proof = self._outside_owner_rename(finding, read, old_file, old, tip, changed)
        if isinstance(proof, OutsideRenameNotProven):
            return proof
        binding = declarations.binding_at(old_file, old, finding.line)
        if isinstance(binding, declarations.UnreadableLocalBinding):
            return OutsideRenameNotProven(self._outside_mapping(read, tip.commit, finding.path, finding.line),
                                         NoOutsideCandidates(), (OutsideFailure.CHILD_UNPROVED,))
        if isinstance(binding, declarations.LocalBinding):
            destination = self._declared_file(tip.commit, proof.path)
            owners = [item for item in destination.declared_items if item.declaration == proof.declaration]
            bindings = [child for item in owners for child in declarations.local_bindings(destination, item)
                        if child.name == binding.name]
            if (len(bindings) != 1 or len(owners) != 1 or bindings[0].closure != binding.closure
                    or len(bindings[0].scope) != len(binding.scope)
                    or old_file.binding_scope(old, binding) != destination.binding_scope(owners[0], bindings[0])):
                return OutsideRenameNotProven(self._outside_mapping(read, tip.commit, finding.path, finding.line),
                                             NoOutsideCandidates(), (OutsideFailure.CHILD_UNPROVED,))
            return replace(proof, line=bindings[0].line)
        site_kind = old_file.site_kind(old, finding.line)
        if site_kind == declarations.DeclarationSite.HEADER:
            return proof
        destination = self._declared_file(tip.commit, proof.path)
        owners = [item for item in destination.declared_items if item.declaration == proof.declaration]
        text = old_file.source_lines[finding.line - 1].strip()
        if len(owners) == 1 and text:
            item = owners[0]
            source_sites = [number for number in range(old.keyword_line + 1, old.last_line)
                            if old_file.source_lines[number - 1].strip() == text]
            target_sites = [number for number in range(item.keyword_line + 1, item.last_line)
                            if destination.source_lines[number - 1].strip() == text]
            # The owner's proof cannot replace a changed child or a statement that is no longer unique.
            if source_sites == [finding.line] and len(target_sites) == 1:
                target_line = target_sites[0]
                if (site_kind == declarations.DeclarationSite.STATEMENT
                        and destination.site_kind(item, target_line) == declarations.DeclarationSite.STATEMENT):
                    return replace(proof, line=target_line)
                # A simple named field or parameter keeps its name, complete text and position.
                child = re.fullmatch(r"(?:pub(?:\([^)]*\))?\s+)?([A-Za-z_][A-Za-z_0-9]*)\s*:[^;]+,?", text)
                if (site_kind == declarations.DeclarationSite.UNSUPPORTED_CHILD and child
                        and destination.site_kind(item, target_line) == declarations.DeclarationSite.UNSUPPORTED_CHILD
                        and target_line - item.keyword_line == finding.line - old.keyword_line):
                    name = child[1]
                    named = re.compile(rf"(?:pub(?:\([^)]*\))?\s+)?{re.escape(name)}\s*:")
                    source_names = [number for number in range(old.keyword_line + 1, old.last_line)
                                    if named.match(old_file.source_lines[number - 1].strip())]
                    target_names = [number for number in range(item.keyword_line + 1, item.last_line)
                                    if named.match(destination.source_lines[number - 1].strip())]
                    if source_names == [finding.line] and target_names == [target_line]:
                        return replace(proof, line=target_line)
        return OutsideRenameNotProven(self._outside_mapping(read, tip.commit, finding.path, finding.line),
                                     NoOutsideCandidates(), (OutsideFailure.CHILD_UNPROVED,))

    def _refresh_site_rows(self) -> None:
        """Discard observed rows only when their authoritative sources change."""
        sources = ("held_findings", "tickets", "judgments", "rule_generations", "rule_texts",
                   "invalidated_held_judgments", "held_cell_corrections", "rename_dispositions", "rule_body_withdrawals")
        versions = tuple(cast(list[tuple[str, int]], self._connection.execute(
            "SELECT source_table,version FROM refill_tables WHERE source_table IN "
            + "(SELECT value FROM json_each(?)) ORDER BY source_table", (json.dumps(sources),)).fetchall()))
        if versions == self._site_source_versions:
            return
        self._site_source_versions = versions
        self._clear_site_rows()

    def _clear_site_rows(self) -> None:
        self._clear_site_proofs()
        self._built_rename_evidence.clear()
        self._built_rename_objects.clear()

    def _clear_site_proofs(self) -> None:
        self._site_evidence.clear()
        self._finding_anchors.clear()
        self._finding_histories.clear()
        self._follow_evidence.clear()
        self._site_rule_families.clear()
        self._site_holding_rows.clear()
        self._inactive_site_holders.clear()
        self._site_rows.clear()
        self._loaded_site_findings.clear()
        self._loaded_site_holders.clear()

    def _source_histories(self, ids: tuple[str, ...]) -> dict[str, FindingSourceHistory]:
        rows = cast(list[tuple[str, str, str, str, str]], self._connection.execute(
            "SELECT h.finding_id,h.anchor_commit,h.followed_from_commit,COALESCE(t.checkpoint,''),COALESCE(t.base,'') "
            + "FROM held_findings h LEFT JOIN tickets t ON t.id=h.ticket "
            + "WHERE h.finding_id IN (SELECT value FROM json_each(?))",
            (json.dumps(ids),)).fetchall())
        return {identity: FindingSourceHistory(anchor, previous, ((checkpoint, base),) if checkpoint or base else ())
                for identity, anchor, previous, checkpoint, base in rows}

    def _load_site_rows(self, findings: tuple[HeldFinding, ...]) -> None:
        """Load histories and judgment domains for requested findings only."""
        self._refresh_site_rows()
        pending = tuple(finding for finding in findings if finding.finding_id not in self._loaded_site_findings)
        if not pending:
            return
        self._finding_histories.update(self._source_histories(tuple(finding.finding_id for finding in pending)))
        for finding in pending:
            holder = (finding.rule, finding.ticket)
            if holder not in self._loaded_site_holders:
                inactive = cast(tuple[int] | None, self._connection.execute(
                    "SELECT 1 FROM judgments j WHERE j.rule=? AND j.ticket=? AND j.verdict!='removed' "
                    + "AND NOT EXISTS (SELECT 1 FROM active_judgments active WHERE active.id=j.id) LIMIT 1", holder).fetchone())
                if inactive is not None:
                    self._inactive_site_holders.add(holder)
                rows = cast(list[tuple[str, str, str, str, Verdict, str, str, str]], self._connection.execute(
                    'SELECT path,rule_blob,input_fingerprint,"commit",verdict,input_scope,declared_scope,read_files '
                    + 'FROM active_judgments WHERE rule=? AND ticket=? ORDER BY recorded_at DESC,id DESC', holder).fetchall())
                self._site_holding_rows[holder] = [
                    (path, Judgment(blob, fingerprint, commit, verdict, CellInputScope(scope), DeclaredInputScope(declared), _read_files(reads), finding.ticket))
                    for path, blob, fingerprint, commit, verdict, scope, declared, reads in rows]
                self._loaded_site_holders.add(holder)
            for path in {finding.path, *(path for path, _ in self._site_holding_rows[holder])}:
                key = (finding.rule, path)
                if key not in self._site_rows:
                    self._site_rows[key] = self._judgments(*key)
            if finding.rule_blob not in self._site_rule_families:
                pinned = cast(tuple[bytes] | None, self._connection.execute(
                    "SELECT text FROM rule_texts WHERE blob=?", (finding.rule_blob,)).fetchone())
                if pinned is not None:
                    try:
                        family = rule_catalog.pinned_family(pinned[0].decode())
                    except UnicodeDecodeError:
                        family = "unreadable"
                    if isinstance(family, str):
                        self._site_rule_families[finding.rule_blob] = family
            self._loaded_site_findings.add(finding.finding_id)

    def _prepare_sites(self, findings: tuple[HeldFinding, ...], tip: RepositoryTip) -> None:
        """Read each needed immutable blob once, using Git's existing batch reader."""
        self._load_site_rows(findings)
        wanted: dict[str, str] = {}
        coordinates: dict[str, set[tuple[str, str]]] = {}
        for finding in findings:
            # Collect both legacy candidates before proving any anchor, so all source reads share one batch.
            candidates = self._anchor_candidates(finding)
            trees = (*(self._tip(commit) for commit in candidates), tip)
            untracked = not candidates and not self._finding_history(finding).judging
            for tree in trees:
                blob = tree.blobs.get(finding.path, "")
                if blob:
                    coordinates.setdefault(blob, set()).add((tree.commit, finding.path))
                    if blob not in self._site_sources and not (self._maintaining_findings and untracked):
                        wanted[blob] = blob
        if isinstance(self.git_cache, GitReadCache):
            self.git_cache.read_blobs(wanted)
            cached = self.git_cache.contents
            contents = ((blob, cached[blob]) for blob in wanted)
        elif wanted and self._maintaining_findings and self._ticket_writer is not None:
            # The batch checks each object ID. Only cached and untracked sources need a separate check.
            fresh: dict[str, bytes] = {}
            for blob, data in blob_contents(self.repo, wanted, report_missing=True):
                if not isinstance(data, bytes):
                    data = _git_bytes(self.repo, "cat-file", "blob", blob).stdout
                fresh[blob] = data
                self._judgment_objects[blob] = True
            contents = fresh.items()
        else:
            contents = blob_contents(self.repo, wanted) if wanted else ()
        if self._maintaining_findings:
            self._finding_objects.update(coordinates)
            if not self._judgment_objects_available(tuple(coordinates)):
                for blob in coordinates:
                    if not self._judgment_objects_available((blob,)):
                        _ = _git_bytes(self.repo, "cat-file", "blob", blob)
        for blob, content in contents:
            self._blob_bytes[blob] = content
            for key in coordinates[blob]:
                self._commit_files[key] = content
            try:
                self._site_sources[blob] = self._source_sites(blob, content.decode())
            except UnicodeDecodeError:
                # Non-UTF-8 is not source evidence.
                continue

    def _site_source(self, tip: RepositoryTip, path: str) -> finding_sites.SourceSites:
        blob = tip.blobs.get(path, "")
        if blob and self._maintaining_findings:
            self._finding_objects.add(blob)
        if not blob:
            return finding_sites.SourceSites("")
        if blob not in self._site_sources:
            content = self._commit_file(tip.commit, path)
            assert isinstance(content, bytes)
            self._site_sources[blob] = self._source_sites(blob, content.decode())
        self._used_site_sources.add(blob)
        return self._site_sources[blob]

    def _unchanged_site_lines(self, before: str, after: str, path: str) -> dict[int, int]:
        key = (before, after, path)
        if key not in self._site_maps:
            proof = self._binding_proofs.get(key)
            if proof is not None and proof.explained and any(isinstance(check, AppliedInCode) for check in proof.checks.values()):
                self._site_maps[key] = dict(proof.line_map)
            else:
                patch = _git(self.repo, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames",
                             "--diff-algorithm=myers", "--no-indent-heuristic", "--unified=0", before, after, "--", path)
                self._site_maps[key] = finding_sites.unchanged_lines(
                    patch, self._site_source(self._tip(before), path), self._site_source(self._tip(after), path))
        return self._site_maps[key]

    def _original_site_inputs(self, finding: HeldFinding, read: RepositoryTip, tip: RepositoryTip,
                              *, line_local: bool = False) -> bool | NeedsJudgment:
        """Retain the original judgment's scope even when today's rule has narrowed it."""
        candidates = [(path, row) for path, row in self._site_holding_rows.get((finding.rule, finding.ticket), ())
                      if _under(finding.path, path)]
        contextual = finding.rule in {
            "global:rust/no-duplicate-implementations.md", "global:rust/one-mechanism-per-behavior.md",
            "global:rust/crate-apis-expose-behavior.md", "global:rust/behavior-lives-in-its-most-cohesive-crate.md",
        }
        if not candidates:
            return (finding.rule, finding.ticket) not in self._inactive_site_holders and line_local and not contextual
        longest = max(len(path) for path, _ in candidates)
        path, row = next((path, row) for path, row in candidates if len(path) == longest)
        if (not self._finding_rule_matches(row.rule_blob, self._component_rule(finding.rule),
                                                           compared_blob=finding.rule_blob) or not self._is_ancestor(row.commit, tip.commit)
                or row not in self._rows_after_removals(self._site_rows[(finding.rule, path)], tip.commit)):
            return False
        scope = _comparison_scope(row.declared_scope, row.input_scope)
        whole_inputs = contextual or row.input_scope in (CellInputScope.CRATE, CellInputScope.MANIFEST)
        if line_local and not whole_inputs:
            return True
        original = self._tip(row.commit)
        if not self._judgment_inputs_match(row, original, scope, path, None):
            return False
        quiet = self._quiet_follow_read
        if isinstance(row.reads, ReadFiles):
            old = _read_inputs(original, path, row.reads)
            if quiet is not None:
                quiet.explicit_paths = tuple(sorted({path, *row.reads.paths}))
            try:
                new = _read_inputs(tip, path, row.reads)
            except LedgerError:
                # The proof includes paths that the current tip lacks.
                return NeedsJudgment("source or input proof unreadable")
        else:
            old = self._scope_inputs(original, scope, path)
            new = self._scope_inputs(tip, scope, path)
            if quiet is not None:
                quiet.scope = (scope, path)
        if whole_inputs:
            return old == new and self._is_ancestor(row.commit, read.commit)
        # A prior follow is site provenance, not authority to reset broader input evidence.
        return ({name: entry for name, entry in old.items() if name != finding.path}
                == {name: entry for name, entry in new.items() if name != finding.path}
                and self._is_ancestor(row.commit, read.commit))

    def finding_site(self, finding: HeldFinding, at: str) -> SiteEvidence:
        """The shared follow result consumed by filing and both refill rank gates."""
        return self.finding_sites((finding,), at)[finding.finding_id]

    def _rust_finding_sites(self, requested: tuple[HeldFinding, ...], at: str) -> dict[str, SiteEvidence]:
        """Share the batch proof with later filing checks at the same tip and ledger revision."""
        revision = self.selection_revision()
        if self.synced_commit() != at:
            raise ChangedBeforeLock("the synced tip changed before Rust read the sites")
        if revision is None or self._rust_sites_snapshot != (at, revision):
            self._rust_sites.clear()
            self._rust_sites_snapshot = None if revision is None else (at, revision)
        ids = tuple(dict.fromkeys(item.finding_id for item in requested if item not in self._rust_sites))
        if ids:
            findings = self._requested_findings(ids)
            rows = self._rust_follow_rows(findings, at, revision, lambda _: False)
            try:
                evidence = {finding: _rust_site_evidence(row["site_evidence"])
                            for finding, row in zip(findings, rows, strict=True)}
            except (KeyError, ValueError, style_reader.ReaderError) as error:
                raise LedgerError(f"cannot decode cargo style finding site evidence: {error}") from error
            self._rust_sites.update(evidence)
        return {item.finding_id: self._rust_sites.get(item, NeedsJudgment("finding changed while reading"))
                for item in requested}

    def finding_sites(self, findings: Iterable[HeldFinding], at: str) -> dict[str, SiteEvidence]:
        """Read missing site evidence together; changed rows never borrow another row's proof."""
        requested = tuple(findings)
        if not requested:
            return {}
        if (self._finding_source == style_config.ReaderSource.RUST
                and (self._ticket_writer is None or self._ticket_snapshot_available())):
            return retry_on_change(lambda: self._rust_finding_sites(requested, at))
        self._refresh_site_rows()
        with self.on_demand_tip_facts():
            tip = self._tip(at)
            missing = tuple(dict.fromkeys(finding.finding_id for finding in requested
                                          if (finding, tip.commit) not in self._follow_evidence))
            if missing:
                with self._finding_observation():
                    _ = self._declaration_reading(missing, tip, lambda _: False)
        return {finding.finding_id: self._follow_evidence.get((finding, tip.commit),
                                                             NeedsJudgment("finding changed while reading"))
                for finding in requested}

    def _site_after_refusal(self, outcome: DeclarationNotRead | DeclarationInPlace, tip: RepositoryTip) -> DeclarationOutcome:
        evidence = self._site_proof(outcome.finding, tip.commit)
        if isinstance(evidence, UnchangedSite):
            return FindingSite(outcome.finding, evidence)
        return outcome

    def _site_proof(self, finding: HeldFinding, at: str) -> SiteEvidence:
        """Additional strict evidence, used only after the existing declaration proofs refuse."""
        self._load_site_rows((finding,))
        tip = self._tip(at)
        key = (finding, tip.commit)
        if key not in self._site_evidence:
            try:
                self._site_evidence[key] = self._finding_site(finding, tip)
            except GitReadFailed:
                raise
            except (LedgerError, UnicodeDecodeError, finding_sites.UnreadableSourceItems, style_footprint.UnreadableTokenSpans):
                if self._quiet_follow_read is not None:
                    self._quiet_follow_read.reusable = False
                self._site_evidence[key] = NeedsJudgment("source or input proof unreadable")
        elif self._quiet_follow_read is not None:
            self._quiet_follow_read.reusable = False
        return self._site_evidence[key]

    def _finding_site(self, finding: HeldFinding, tip: RepositoryTip) -> SiteEvidence:
        if not isinstance(finding.state, (Unfiled, Filed)) or not finding.path.endswith(".rs"):
            return NeedsJudgment("not an open Rust finding")
        if ((finding.rule, finding.ticket) in self._inactive_site_holders
                and not self._site_holding_rows.get((finding.rule, finding.ticket))):
            return NeedsJudgment("judgment belongs to an inactive rule generation")
        anchor = self.finding_anchor(finding)
        if isinstance(anchor, NeedsJudgment):
            return anchor
        read = anchor.commit
        rows = self._site_rows.get((finding.rule, finding.path), ())
        # Share the removal rule with coverage. Include the site's commit as a candidate even if
        # this legacy finding has no matching cell row.
        site_row = Judgment(finding.rule_blob, "", read, "held", CellInputScope.FILE, DeclaredInputScope.FILE)
        eligible = self._rows_after_removals((site_row, *rows), tip.commit)
        history = self._finding_history(finding)
        # Following changes the coordinate, never the original judgment's ancestry or removal barrier.
        original_anchor = history.anchor_commit or (anchor.commit if isinstance(finding.follow, NotFollowed) else "")
        original = self._judged_from(((original_anchor, ""),)) if original_anchor else self._judged_from(history.judging)
        if isinstance(original, NoJudgedCommit):
            return NeedsJudgment("no original judgment commit")
        original_row = replace(site_row, commit=original.commit)
        if (not self._is_ancestor(original.commit, read) or not self._is_ancestor(read, tip.commit)
                or site_row not in eligible
                or original_row not in self._rows_after_removals((original_row, *rows), tip.commit)):
            return NeedsJudgment("judgment crossed ancestry or removal boundary")
        before = self._tip(read)
        definition = next((rule for rule in self._catalog
                           if rule.rule_id == base_rule(finding.rule)), None)
        family = self._site_rule_families.get(finding.rule_blob, "")
        if not family and definition is not None and self._finding_rule_matches(finding.rule_blob, definition):
            family = definition.family or ""
        for tree in (before, tip):
            entry = tree.entries.get(finding.path)
            if entry is not None and entry.mode not in REGULAR_FILE_MODES:
                return NeedsJudgment("not a regular source file")
        if family not in ("names", "values", "types", "modules"):
            return NeedsJudgment("pinned rule family unreadable")
        original_inputs = self._original_site_inputs(finding, before, tip, line_local=family in ("names", "values"))
        if isinstance(original_inputs, NeedsJudgment):
            return original_inputs
        if not original_inputs:
            return NeedsJudgment("original context inputs changed or missing")
        old = self._site_source(before, finding.path)
        new = self._site_source(tip, finding.path)
        # The unchanged-file carry retains descriptive legacy findings; bulk still compares physical bytes.
        # Reject an unproved owner before accepting an unchanged file.
        try:
            _ = old.owner_chain(finding.line), new.items
        except finding_sites.UnreadableSourceItems:
            # These checks read only the anchored coordinate and the two source blobs.
            return NeedsJudgment("source or input proof unreadable")
        if before.blobs.get(finding.path) == tip.blobs.get(finding.path) and finding.path in tip.blobs:
            return UnchangedSite(finding.path, finding.line, anchor)
        if not (1 <= finding.line <= len(old.lines)):
            return NeedsJudgment("old source coordinate unreadable")
        line = old.lines[finding.line - 1]
        if not line.strip() or finding.text.strip() != line.strip():
            return NeedsJudgment("finding text is not its old source line")
        if finding.kind == "type" and not old.locates_subject(finding.line, finding.before):
            return NeedsJudgment("proposed type subject is not located in its original item")
        mapped = self._unchanged_site_lines(read, tip.commit, finding.path).get(finding.line, 0)
        if (mapped and mapped <= len(new.lines) and line == new.lines[mapped - 1]
                and old.same_owner(finding.line, new, mapped)):
            if family in ("names", "values"):
                return UnchangedSite(finding.path, mapped, anchor)
            if old.same_item(finding.line, new, mapped):
                return UnchangedSite(finding.path, mapped, anchor)
            return NeedsJudgment("enclosing item, owner, imports or original inputs changed")
        return NeedsJudgment("unchanged source site not proved")

    def finding_input_identity(self, finding: HeldFinding) -> str:
        """The judgment row and source history; execution ownership is deliberately separate."""
        self._load_site_rows((finding,))
        fields = (finding.rule, finding.rule_blob, finding.path, finding.line, finding.text,
                  finding.kind, finding.before, finding.after, finding.ticket,
                  asdict(finding.follow), asdict(self._finding_history(finding)))
        return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()

    def _kept_for_open_build(self, finding: HeldFinding) -> KeptForOpenBuild | None:
        if isinstance(finding.build_ticket, BuildTicket):
            ticket = self._ticket(finding.build_ticket.ticket)
            if ticket["state"] not in FINAL_TICKET_STATES:
                return KeptForOpenBuild(finding, ticket["id"])
        return None

    @staticmethod
    def _file_rename_sources(finding: HeldFinding) -> tuple[str, ...]:
        judged_path = (finding.follow.from_path if isinstance(finding.follow, FollowedDeclaration)
                       and finding.follow.from_path else finding.path)
        return approved_renames.file_rename_sources(judged_path, finding.before, finding.after)

    def _missing_file_rename_source(self, finding: HeldFinding, tip: RepositoryTip) -> str | None:
        if finding.kind != "rename":
            return None
        return next((path for path in self._file_rename_sources(finding) if path not in tip.blobs), None)

    def _declaration_unread(self, finding: HeldFinding) -> bool:
        if not isinstance(finding.state, (Unfiled, Filed)) or PurePosixPath(finding.path).suffix != ".rs":
            return True
        if isinstance(finding.state, Unfiled):
            judging = cast(list[tuple[TicketState]], self._connection.execute(
                "SELECT state FROM tickets WHERE id=?", (finding.ticket,)).fetchall())
            return bool(judging and judging[0][0] in ("assigned", "checkpointed"))
        return False

    def _declaration_outcome(self, finding: HeldFinding, tip: RepositoryTip, rust_files: frozenset[str],
                             approved: Callable[[Path], bool], renames: tuple[BuiltRename, ...],
                             built_findings: tuple[HeldFinding, ...],
                             ) -> DeclarationOutcome:
        if self._declaration_unread(finding):
            return DeclarationNotRead(finding)
        if (missing := self._missing_file_rename_source(finding, tip)) is not None:
            kept = self._kept_for_open_build(finding)
            return kept if kept is not None else DeclarationRemoved(finding, missing)
        anchor = self.finding_anchor(finding)
        if isinstance(anchor, NeedsJudgment):
            return DeclarationNotRead(finding)
        read = anchor.commit
        if not self._is_ancestor(read, tip.commit):
            return DeclarationNotRead(finding)
        changed = self._changed_since(read, tip.commit)
        if finding.path not in changed:
            return DeclarationInPlace(finding)
        old_file = self._declared_file(read, finding.path)
        old = old_file.declaration_at(finding.line)
        if not isinstance(old, DeclaredItem):
            return self._site_after_refusal(DeclarationNotRead(finding), tip)
        declaration = old.declaration
        requirement = _trait_requirement(old, read, finding.path)
        if isinstance(old.implemented_trait, UnreadableImplementedTrait):
            return TraitIdentityUncertain(finding, declaration)
        if (self._quiet_follow_read is not None and isinstance(requirement, RequiredTraitMembership)
                and not isinstance(requirement.implemented_trait, NoImplementedTrait)):
            self._quiet_follow_read.reusable = False
        in_place = self._matching_items(finding, declaration, requirement, tip.commit, finding.path)
        if isinstance(in_place, TraitIdentityUncertain):
            return in_place
        if in_place:
            return self._site_after_refusal(DeclarationInPlace(finding), tip)
        # A destination must gain the same member, including its proved trait identity.
        found: dict[str, tuple[DeclaredItem, ...]] = {}
        for path in self.files_naming(tip.commit, declaration.name):
            if path == finding.path or path not in rust_files or path not in changed:
                continue
            prior = self._matching_items(finding, declaration, requirement, read, path)
            items = self._matching_items(finding, declaration, requirement, tip.commit, path)
            if isinstance(prior, TraitIdentityUncertain):
                return prior
            if isinstance(items, TraitIdentityUncertain):
                return items
            if items and not prior:
                found[path] = items
        if len(found) > 1 or any(len(items) != 1 for items in found.values()):
            return DeclaredInSeveralFiles(finding, declaration, tuple(sorted(found)),
                                          self._outside_refusal_evidence(finding, read, old_file, old, tip, changed))
        for path in found:
            if isinstance(finding.state, Filed) and tip.crate(path) != tip.crate(finding.path):
                return DeclaredInAnotherCrate(finding, declaration, path,
                                              self._outside_refusal_evidence(finding, read, old_file, old, tip, changed))
        # The open build holds the finding whatever the rename check would find, so the check does not run.
        if (kept := self._kept_for_open_build(finding)) is not None:
            return kept
        if found:
            path, items = next(iter(found.items()))
            item, = items
            return self._moved_site(finding, old_file, old, declaration, tip, path, item)
        after_builds = self._built_renaming(finding, read, old, tip, approved, renames)
        if isinstance(after_builds, TraitIdentityUncertain):
            return after_builds
        renamed = self._renamed_site(finding, read, old_file, old, after_builds, tip, rust_files, changed, approved)
        if not isinstance(renamed, NoRenamedSite):
            return renamed
        if isinstance(after_builds, RenamedByBuilds):
            followed = self._followed_rename(finding, read, old_file, old, after_builds, tip, rust_files, changed)
            if not isinstance(followed, NoRenamedSite):
                return followed
        if isinstance(finding.state, Filed) and finding.path in tip.blobs and finding.path not in rust_files:
            return DeclarationGoneFromFile(finding, declaration)
        # A refused subject question keeps the established transition, without a ledger-wide name veto.
        invalid_type = any(built.path == finding.path and built.kind == "type"
                           and not isinstance(_item_rename(built.kind, built.before, built.after), ItemRename)
                           and (head := _ITEM_HEAD.fullmatch(built.before.strip()))
                           and (head[1], head[2]) == (declaration.keyword, declaration.name) for built in built_findings)
        if isinstance(after_builds, (RenamedByBuilds, RefusedBuiltRename)) or invalid_type:
            if isinstance(finding.state, Filed) and finding.path in tip.blobs:
                return DeclarationGoneFromFile(finding, declaration)
            return DeclarationRemoved(finding, declaration)
        outside = self._outside_rename(finding, read, old_file, old, tip, changed)
        # Search first. A scoped built pair that also names a gained candidate keeps the prior filed refusal.
        # This is no authority to follow or withdraw an unfiled row, and an old spelling alone is insufficient.
        if isinstance(finding.state, Filed) and finding.path in tip.blobs:
            targets = ((outside.declaration,) if isinstance(outside, OutsideRenameProven) else
                       tuple(item.declaration for item in outside.candidates.items
                             if OutsideFailure.NOT_GAINED not in item.checks)
                       if isinstance(outside.candidates, OutsideCandidates) else ())
            if any(tip.crate(built.path) == tip.crate(finding.path)
                   and isinstance(built.rename.scope, (ModuleQualified, TypeQualified))
                   and built.rename.old == declaration.name and approved(built.proposal)
                   and any(target.keyword == declaration.keyword and target.owner == declaration.owner
                           and target.name == built.rename.new for target in targets) for built in renames):
                return DeclarationGoneFromFile(finding, declaration)
        if isinstance(outside, OutsideRenameProven):
            # An exact competing built pair keeps a filed decision at its original site. A name alone cannot
            # block the search, and an outside-crate decision cannot withdraw an unfiled finding.
            if isinstance(finding.state, Filed) and finding.path in tip.blobs:
                for built in renames:
                    if (tip.crate(built.path) == tip.crate(finding.path) or not approved(built.proposal)
                            or (built.rename.old, built.rename.new) != (declaration.name, outside.declaration.name)):
                        continue
                    scope = built.rename.scope
                    owner = declaration.owner
                    if (isinstance(scope, UnqualifiedName)
                            or isinstance(scope, ModuleQualified) and scope.module == _module_name(finding.path)
                            or isinstance(scope, TypeQualified) and isinstance(owner, ImplOrTraitItem)
                            and (scope.type_name == owner.name or isinstance(old.implemented_trait, ImplementedTrait)
                                 and scope.type_name == old.implemented_trait.path[-1])):
                        return DeclarationGoneFromFile(finding, declaration)
            return DeclarationMoved(finding, outside.declaration, outside.path, outside.line)
        if OutsideFailure.OLD_NAME_PRESENT not in outside.reasons:
            return OutsideRenameUnresolved(finding, declaration, outside)
        if isinstance(finding.state, Filed) and finding.path in tip.blobs:
            return DeclarationGoneFromFile(finding, declaration, outside)
        return DeclarationRemoved(finding, declaration, outside)

    def _renamed_site(self, finding: HeldFinding, read: str, old_file: DeclaredFile, old: DeclaredItem,
                      after_builds: BuiltRenaming, tip: RepositoryTip, rust_files: frozenset[str], changed: frozenset[str],
                      approved: Callable[[Path], bool],
                      ) -> DeclarationRenamed | RenameAwaitingApproval | DeclaredInSeveralFiles | DeclaredInAnotherCrate | DeclarationGoneFromFile | NoRenamedSite | TraitIdentityUncertain:
        """Where a filed rename's after name is declared at the tip with the keyword and owner of its gone declaration,
        else with the owner that the built renames gave it.

        A file counts only when it gained that declaration since the read commit; this holds for the finding's own
        file too, which is checked first. Several files or a file in another crate leave the finding, as a move does.
        The applied check must not find the rename not applied at the site, so reopen does not file it again at once.
        A rename in a decision that the user has not approved waits for the answer.
        """
        declaration = old.declaration
        state = finding.state
        old_name = finding.before.strip().split("::")[-1]
        new_name = finding.after.strip().split("::")[-1]
        # A variant or field line reads as its enum or struct, so its before name is not the declaration's name.
        if (not isinstance(state, Filed) or finding.kind != "rename" or old_name != declaration.name
                or new_name == old_name or not style_footprint.IDENTIFIER.fullmatch(new_name)):
            return NoRenamedSite()
        renamed = Declaration(declaration.keyword, new_name, declaration.owner)
        requirement = _trait_requirement(old, read, finding.path)
        found = self._gaining_files(finding, read, renamed, requirement, tip, rust_files, changed)
        if isinstance(found, TraitIdentityUncertain):
            return found
        # The owner's own name comes first: a built rename of another type of that name, or one that a later commit put
        # back, gives the owner a new name that the code does not use.
        if (not found and isinstance(after_builds, RenamedByBuilds)
                and (after_builds.declaration.owner != declaration.owner
                     or after_builds.trait_requirement != requirement)):
            renamed = Declaration(declaration.keyword, new_name, after_builds.declaration.owner)
            found = self._gaining_files(finding, read, renamed, after_builds.trait_requirement, tip, rust_files, changed)
            if isinstance(found, TraitIdentityUncertain):
                return found
        if len(found) > 1 or any(len(items) != 1 for items in found.values()):
            return DeclaredInSeveralFiles(finding, renamed, tuple(sorted(found)))
        if not found:
            return NoRenamedSite()
        path, items = next(iter(found.items()))
        item, = items
        if tip.crate(path) != tip.crate(finding.path):
            return DeclaredInAnotherCrate(finding, renamed, path)
        if isinstance(applied_check(finding.kind, finding.before, finding.after, path,
                                    lambda read_path: self._commit_file(tip.commit, read_path)), RenameNotApplied):
            return DeclarationGoneFromFile(finding, declaration)
        if not approved(state.proposal):
            return RenameAwaitingApproval(finding)
        return DeclarationRenamed(finding, declaration, renamed, path,
                                  moved_site_line(old_file, finding.line, old, self._declared_file(tip.commit, path), item))

    def _built_renaming(self, finding: HeldFinding, read: str, original: DeclaredItem, tip: RepositoryTip,
                        approved: Callable[[Path], bool], renames: tuple[BuiltRename, ...]) -> BuiltRenaming:
        """The new names that the built renames of approved decisions in the finding's crate gave its item and the impl
        or trait that holds it.

        Each name follows its renames one after another, and stops at a name with two new names or at a name it had
        before. A name keeps its old name when the finding's own rename names it. A rename names the item only when its
        scope holds the item: a module path names a module item in a file of that module, and a type path names an
        item of that type's impl or trait under any name the renames gave the type. A built `Self` path has the type
        of its own impl or trait.
        """
        declaration = original.declaration
        requirement = _trait_requirement(original, read, finding.path)
        own = _item_rename(finding.kind, finding.before, finding.after)
        crate = tip.crate(finding.path)
        module = _module_name(finding.path)
        # The built finding can sit at a call site in any file of the crate; the gaining-file search still guards it.
        in_crate = tuple(built_rename for built_rename in renames if tip.crate(built_rename.path) == crate)

        uncertain_traits: list[BuiltRename] = []
        examined: set[BuiltRename] = set()

        def renamed(name: str, holds_item: Callable[[BuiltRename], bool]) -> tuple[str, ...]:
            """name, then each new name the renames gave it in turn, up to a name with two new names or a name the chain
            already holds; name alone when the finding's own rename names it."""
            names = (name,)
            questions = tuple(built for built in in_crate if built.rename.old == name)
            questions = tuple(built for built in questions if holds_item(built))
            examined.update(questions)
            if isinstance(own, ItemRename) and own.old == name:
                return names
            while questions:
                new = {built.rename.new for built in questions if approved(built.proposal)}
                if not new or len(new) > 1 or not new.isdisjoint(names):
                    return names
                names = (*names, *new)
                questions = tuple(built for built in in_crate if built.rename.old == names[-1])
                questions = tuple(built for built in questions if holds_item(built))
                examined.update(questions)
            return names

        def module_item(built: BuiltRename) -> bool:
            scope = built.rename.scope
            return isinstance(scope, UnqualifiedName) or (isinstance(scope, ModuleQualified) and scope.module == module)

        owner = declaration.owner
        if not isinstance(owner, ImplOrTraitItem):
            names = renamed(declaration.name, module_item)
            if len(names) == 1:
                return RefusedBuiltRename() if examined else NoBuiltRename()
            return RenamedByBuilds(Declaration(declaration.keyword, names[-1], owner), requirement)
        # The impl's type and its implemented trait have separate name histories.
        def owner_item(built: BuiltRename) -> bool:
            scope = built.rename.scope
            if module_item(built):
                return True
            if not isinstance(scope, ModuleQualified):
                return False
            return any(tip.crate(path) == crate and _module_name(path) == scope.module
                       and any(item.declaration.name == owner.name
                               and item.declaration.keyword in ("struct", "enum", "union", "trait", "type")
                               and not isinstance(item.declaration.owner, ImplOrTraitItem)
                               for item in self._file_items(read, path))
                       for path in self.files_naming(read, owner.name))

        owners = renamed(owner.name, owner_item)
        traits: tuple[str, ...] = ()
        membership = original.implemented_trait
        if isinstance(membership, ImplementedTrait):
            trait_name = membership.path[-1]

            references = {trait_name: RequiredTraitMembership(membership, read, finding.path)}

            def trait_matches(built: BuiltRename, path: tuple[str, ...]) -> bool:
                reference = references.get(path[-1], references[trait_name])
                trait = reference.implemented_trait
                if not isinstance(trait, ImplementedTrait):
                    return False
                identity = self._trait_rename_identity(trait, reference.commit, reference.path, built, path)
                if identity == TraitIdentity.UNCERTAIN and path == (trait.path[-1],) and path[-1] != trait_name:
                    resolved = self._trait_import_path(built.before_commit, built.before_path, path, built.before_position)
                    # A proved rename grants its new name before a later build declares it. Imports still decide
                    # that name first, and another declared trait prevents this chain from proving identity.
                    declared = any(
                        item.declaration.keyword == "trait" and item.declaration.name == path[-1]
                        and not isinstance(item.declaration.owner, ImplOrTraitItem)
                        for candidate in self.files_naming(built.before_commit, path[-1])
                        if candidate in tip.rust_files and tip.crate(candidate) == crate
                        for item in self._file_items(built.before_commit, candidate))
                    if isinstance(resolved, ResolvedTraitPath) and resolved.path == path and not declared:
                        identity = TraitIdentity.SAME
                if identity == TraitIdentity.UNCERTAIN:
                    uncertain_traits.append(built)
                return identity == TraitIdentity.SAME

            def trait_item(built: BuiltRename) -> bool:
                scope = built.rename.scope
                if isinstance(scope, UnqualifiedName):
                    matches = trait_matches(built, (built.rename.old,))
                else:
                    matches = (isinstance(scope, ModuleQualified)
                               and trait_matches(built, (scope.module, built.rename.old)))
                if matches:
                    reference = references[built.rename.old]
                    trait = reference.implemented_trait
                    if isinstance(trait, ImplementedTrait):
                        # The before name belongs to the read commit; the new name belongs to the build commit.
                        references[built.rename.new] = RequiredTraitMembership(
                            ImplementedTrait((*trait.path[:-1], built.rename.new), trait.arguments, built.position), built.commit, built.path)
                return matches

            traits = renamed(trait_name, trait_item)
            requirement = references[traits[-1]]

        def impl_or_trait_item(built: BuiltRename) -> bool:
            scope = built.rename.scope
            if isinstance(scope, UnqualifiedName):
                return True
            if not isinstance(scope, TypeQualified):
                return False
            if scope.type_name in traits and isinstance(membership, ImplementedTrait):
                return trait_matches(built, (scope.type_name,))
            return scope.type_name in owners

        names = renamed(declaration.name, impl_or_trait_item)
        if uncertain_traits:
            # Uncertain authority matters only when a destination could have gained the renamed item.
            for built in uncertain_traits:
                scope = built.rename.scope
                candidate = (Declaration(declaration.keyword, built.rename.new, ImplOrTraitItem(owners[-1]))
                             if isinstance(scope, TypeQualified) else
                             Declaration(declaration.keyword, names[-1], ImplOrTraitItem(owners[-1])))
                if self._gaining_files(finding, read, candidate, UnrestrictedTraitMembership(), tip,
                                       frozenset(tip.rust_files), self._changed_since(read, tip.commit)):
                    return TraitIdentityUncertain(finding, declaration)
            # No renamed destination exists. Keep the established plain-deletion result for this trait question.
            return RefusedBuiltRename()
        if len(names) == 1 and len(owners) == 1 and len(traits) <= 1:
            return RefusedBuiltRename() if examined else NoBuiltRename()
        return RenamedByBuilds(Declaration(declaration.keyword, names[-1], ImplOrTraitItem(owners[-1])), requirement)

    def _followed_rename(self, finding: HeldFinding, read: str, old_file: DeclaredFile, old: DeclaredItem,
                         after_builds: RenamedByBuilds, tip: RepositoryTip, rust_files: frozenset[str], changed: frozenset[str],
                         ) -> (DeclarationMoved | StatementNotFollowed | DeclaredInSeveralFiles | DeclaredInAnotherCrate | NoRenamedSite
                               | TraitIdentityUncertain):
        """Where the finding's item is declared at the tip under the new names that the built renames gave it.

        Several gaining files or a filed finding's file in another crate leave the finding, as a move does.
        """
        renamed = after_builds.declaration
        found = self._gaining_files(finding, read, renamed, after_builds.trait_requirement, tip, rust_files, changed)
        if isinstance(found, TraitIdentityUncertain):
            return found
        if len(found) > 1 or any(len(items) != 1 for items in found.values()):
            return DeclaredInSeveralFiles(finding, renamed, tuple(sorted(found)))
        if not found:
            return NoRenamedSite()
        path, items = next(iter(found.items()))
        item, = items
        if isinstance(finding.state, Filed) and tip.crate(path) != tip.crate(finding.path):
            return DeclaredInAnotherCrate(finding, renamed, path)
        return self._moved_site(finding, old_file, old, renamed, tip, path, item)

    def _moved_site(self, finding: HeldFinding, old_file: DeclaredFile, old: DeclaredItem, declaration: Declaration,
                    tip: RepositoryTip, path: str, item: DeclaredItem) -> DeclarationMoved | StatementNotFollowed:
        """The finding's site in item, the one declaration of path at the tip that its old item moved to.

        A statement line of a function follows only to the one statement line of the function there that holds the
        finding's text; another site follows as moved_site_line reads it.
        """
        destination = self._declared_file(tip.commit, path)
        if old_file.site_kind(old, finding.line) != declarations.DeclarationSite.STATEMENT:
            return DeclarationMoved(finding, declaration, path, moved_site_line(old_file, finding.line, old, destination, item))
        site = declarations.statement_site(destination, item, finding.text)
        if isinstance(site, declarations.StatementRefusal):
            return StatementNotFollowed(finding, declaration, path, site)
        return DeclarationMoved(finding, declaration, path, site)

    def _gaining_files(self, finding: HeldFinding, read: str, renamed: Declaration, requirement: TraitRequirement,
                       tip: RepositoryTip, rust_files: frozenset[str], changed: frozenset[str],
                       ) -> dict[str, tuple[DeclaredItem, ...]] | TraitIdentityUncertain:
        """Find gained members; an uncertain source or destination keeps the finding."""
        found: dict[str, tuple[DeclaredItem, ...]] = {}
        for path in (finding.path, *self.files_naming(tip.commit, renamed.name)):
            if path != finding.path and (path not in rust_files or path not in changed):
                continue
            prior = self._matching_items(finding, renamed, requirement, read, path)
            current = self._matching_items(finding, renamed, requirement, tip.commit, path)
            if isinstance(prior, TraitIdentityUncertain):
                return prior
            if isinstance(current, TraitIdentityUncertain):
                return current
            if current and not prior:
                if path == finding.path:
                    return {path: current}
                found[path] = current
        return found

    def _built_renames(self, tip: RepositoryTip) -> BuiltRenameEvidence:
        self._refresh_site_rows()
        if tip.commit in self._built_rename_evidence:
            if self._maintaining_findings:
                objects = tuple(self._built_rename_objects.get(tip.commit, ()))
                if not self._judgment_objects_available(objects):
                    for object_id in objects:
                        if not self._judgment_objects_available((object_id,)):
                            _ = _git_bytes(self.repo, "cat-file", "-p", object_id)
            return self._built_rename_evidence[tip.commit]
        built_renames: list[BuiltRename] = []
        required_objects: set[str] = set()
        built_findings = self.held_findings(HeldFindingsInState("built"))
        if self._maintaining_findings:
            self._finding_results().prepare(tuple(finding.finding_id for finding in built_findings), "built", self._judgment_objects_available)
        for finding in built_findings:
            if self._follow_outcomes_only and len(self._tips) > FOLLOW_BUILT_TREES:
                for commit in tuple(self._tips):
                    if commit != tip.commit:
                        self._release_declaration_commit(commit)
            with self._parsed_source_scope():
                if not self._maintaining_findings:
                    built_renames.extend(self._built_rename_for(finding))
                    continue
                results = self._finding_results()
                identity = (encode_proof(finding), self._search_locale())
                stored = results.load(finding.finding_id, "built", identity, self._judgment_objects_available, lambda _: False)
                if isinstance(stored, StoredFindingProof):
                    required_objects.update(stored.objects)
                    built_renames.extend(cast(tuple[BuiltRename, ...], self._decode_finding_proof(stored.result)))
                    continue
                versions = results.facts.source_versions()
                with self._finding_sources():
                    endpoints = self._built_rename_for(finding)
                    objects = tuple(sorted(self._finding_objects))
                    required_objects.update(objects)
                    if self._judgment_objects_available(objects):
                        rename = endpoints[0].rename if endpoints else NoItemRename()
                        results.store(finding.finding_id, "built", identity, endpoints, versions,
                                      self._finding_edges(finding, built=True), objects, (),
                                      crate=tip.crate(finding.path),
                                      old_name=rename.old if isinstance(rename, ItemRename) else "",
                                      new_name=rename.new if isinstance(rename, ItemRename) else "",
                                      owner=encode_proof(rename.scope) if isinstance(rename, ItemRename) else "")
                    built_renames.extend(endpoints)
        evidence = BuiltRenameEvidence(built_findings, tuple(built_renames))
        self._built_rename_evidence[tip.commit] = evidence
        if self._maintaining_findings:
            self._built_rename_objects[tip.commit] = tuple(sorted(required_objects))
        return evidence

    def _built_rename_for(self, finding: HeldFinding) -> tuple[BuiltRename, ...]:
        """Read one built finding's endpoints without applying decision approval."""
        self._load_site_rows((finding,))
        rename = _item_rename(finding.kind, finding.before, finding.after)
        if isinstance(finding.state, Built) and isinstance(rename, ItemRename):
            judged = self.judged_commit(finding)
            if isinstance(judged, NoJudgedCommit):
                return ()
            read = JudgedCommit(finding.follow.commit) if isinstance(finding.follow, FollowedDeclaration) else judged
            before_path = finding.follow.from_path if isinstance(finding.follow, FollowedDeclaration) else finding.path
            before_line = finding.follow.from_line if isinstance(finding.follow, FollowedDeclaration) else finding.line
            history = self._finding_history(finding)
            # The preceding coordinate belongs to the preceding follow, not the first judgment.
            previous = (history.previous_site_commit or judged.commit) if isinstance(finding.follow, FollowedDeclaration) else history.anchor_commit or judged.commit
            anchor = FindingAnchor(previous, before_path, before_line)
            if isinstance(rename.scope, SelfQualified):
                item = self._declared_file(read.commit, finding.path).declaration_at(finding.line)
                if not isinstance(item, DeclaredItem) or not isinstance(item.declaration.owner, ImplOrTraitItem):
                    return ()
                rename = ItemRename(rename.old, rename.new, TypeQualified(item.declaration.owner.name))
            return (BuiltRename(
                rename, finding.path, read.commit, before_path, anchor.commit, finding.state.proposal,
                self._trait_site_position(anchor.commit, before_path, before_line, finding.before),
                self._trait_site_position(read.commit, finding.path, finding.line, finding.after)),)
        return ()

    def _release_declaration_commit(self, commit: str) -> None:
        """Release historical bytes and comparison data after their findings finish."""
        self._commit_files = {key: value for key, value in self._commit_files.items() if key[0] != commit}
        kept = {id(value) for value in self._commit_files.values()}
        self._blob_bytes = {blob: value for blob, value in self._blob_bytes.items() if id(value) in kept}
        self._item_bodies = {key: value for key, value in self._item_bodies.items() if key[0] != commit}
        self._name_sites = {key: value for key, value in self._name_sites.items() if key[0] != commit}
        self._outside_bodies = {key: value for key, value in self._outside_bodies.items() if key[0] != commit and key[2] != commit}
        self._outside_diffs = {key: value for key, value in self._outside_diffs.items() if commit not in key[:2]}
        self._file_modules = {key: value for key, value in self._file_modules.items() if key[0] != commit}
        self._extern_names = {key: value for key, value in self._extern_names.items() if key[0] != commit}
        self._binding_proofs = {key: value for key, value in self._binding_proofs.items() if key[2] != commit}
        self._site_maps = {key: value for key, value in self._site_maps.items() if commit not in key[:2]}
        # A historical tree inventory and its search domains are rebuilt if a later group reads them again.
        _ = self._tips.pop(commit, None)
        self._search_domains = {key: value for key, value in self._search_domains.items() if key[0] != commit}

    def _declaration_reading(self, finding_ids: tuple[str, ...], tip: RepositoryTip,
                             approved: Callable[[Path], bool]) -> DeclarationReading:
        try:
            return self._read_declaration_groups(finding_ids, tip, approved)
        finally:
            self._release_declaration_sources(tip.commit)

    def _release_declaration_sources(self, commit: str) -> None:
        self._site_sources.clear()
        self._used_site_sources.clear()
        self._parsed_files.clear()
        self._declared_blobs.clear()
        self._active_declarations.clear()
        self._commit_files.clear()
        self._blob_bytes.clear()
        self._item_bodies.clear()
        self._name_sites.clear()
        self._outside_diffs.clear()
        self._tips.clear()
        self._inputs.clear()
        self._declared_files = {key: items for key, items in self._declared_files.items() if key[0] == commit}
        self._file_modules.clear()
        self._extern_names.clear()
        self._extern_file_names.clear()
        self._trait_imports.clear()
        self._trait_positions.clear()
        self._module_links.clear()
        self._type_header_conditions.clear()
        style_footprint.tokenized_text.cache_clear()

    def _read_declaration_groups(self, finding_ids: tuple[str, ...], tip: RepositoryTip,
                                 approved: Callable[[Path], bool]) -> DeclarationReading:
        if self._maintaining_findings:
            if self._ticket_writer is not None:
                return self._rust_maintained_follow(self._ticket_writer, finding_ids, tip, approved)
            return self._maintained_declaration_groups(finding_ids, tip, approved)
        return self._compute_declaration_groups(finding_ids, tip, approved)

    def _requested_findings(self, finding_ids: tuple[str, ...]) -> tuple[HeldFinding, ...]:
        rows = self._held_rows("WHERE h.finding_id IN (SELECT value FROM json_each(?))", (json.dumps(finding_ids),))
        findings = {row[0]: self._held_from(row) for row in rows}
        return tuple(findings[identity] if identity in findings else self._held(identity) for identity in finding_ids)

    @staticmethod
    def _follow_identity(finding: HeldFinding, tip: RepositoryTip, catalog: str,
                         locale: tuple[str, ...]) -> tuple[str, str, str, tuple[str, ...], *tuple[str, ...]]:
        version = ("file-rename-follow",) if finding.kind == "rename" else ()
        return encode_proof(finding), tip.commit, catalog, locale, *version

    def _unchanged_follow_identity(self, finding: HeldFinding, tip: RepositoryTip, encoded: str,
                                   catalog: str, locale: tuple[str, ...]) -> tuple[object, ...]:
        entry = tip.entries.get(finding.path)
        # Include the mode, since the declaration reader treats a mode change as a path change.
        mode, object_id = (entry.mode, entry.object) if entry is not None else ("", "")
        identity = (encoded, catalog, locale, mode, object_id)
        if finding.kind != "rename":
            return identity
        presence = tuple((path, path in tip.blobs) for path in self._file_rename_sources(finding))
        return (*identity, "file-rename-follow", presence)

    def _quiet_follow_site_inputs(self, tip: RepositoryTip, paths: tuple[str, ...],
                                  scope: tuple[CellInputScope, str] | None) -> str:
        if not paths and scope is None:
            return ""
        key = (tip.commit, paths, scope)
        if key not in self._quiet_follow_inputs:
            selected = (_inputs(tip, *scope) if scope is not None else
                        {path: tip.entries[path] for path in paths if path in tip.entries})
            self._quiet_follow_inputs[key] = input_identity(tuple(
                (path, entry.mode, entry.kind, entry.object) for path, entry in sorted(selected.items())))
        return self._quiet_follow_inputs[key]

    def _reuse_quiet_follow(self, stored: StoredFindingProof | UnstoredFact, finding: HeldFinding,
                            tip: RepositoryTip) -> DeclarationInPlace | DeclarationNotRead | None:
        if isinstance(stored, UnstoredFact):
            return None
        proof = cast(QuietFollowProof, self._decode_finding_proof(stored.result))
        if not self._read_ancestry(proof.witness, tip.commit):
            return None
        if any(self._read_ancestry(commit, tip.commit) != answer for commit, answer in proof.ancestry):
            return None
        try:
            if self._quiet_follow_site_inputs(tip, proof.explicit_paths, proof.scope) != proof.site_inputs:
                return None
        except GitReadFailed:
            raise
        except LedgerError:
            return None
        return DeclarationInPlace(finding) if proof.in_place else DeclarationNotRead(finding)

    def _rust_follow_groups(self, findings: tuple[HeldFinding, ...], tip: RepositoryTip,
                            proofs: dict[str, QuietFollowProof], outcomes: dict[str, DeclarationOutcome],
                            quiet: Callable[[DeclarationInPlace | DeclarationNotRead, tuple[str, ...]], None],
                            revision: int) -> tuple[tuple[str, ...], ...]:
        available = [item for item in findings if self._missing_file_rename_source(item, tip) is None]
        answers: dict[str, dict[str, object]] = {}
        if available:
            reply = self._ticket_read("quiet_follow", tip=tip.commit, ids=[item.finding_id for item in available],
                                      proofs={key: {"witness": proof.witness, "ancestry": proof.ancestry,
                                                    "in_place": proof.in_place} for key, proof in proofs.items()})
            if revision != reply["revision"] or revision != self.revision():
                raise ChangedBeforeLock("the ledger changed during follow")
            answers = {item.finding_id: json_object(row) for item, row in
                       zip(available, json_list(reply["answers"]), strict=True)}
        groups: dict[tuple[str, ...], list[str]] = {}
        for item in findings:
            key = item.finding_id
            answer = answers.get(key, {"group": []})
            if "reuse" in answer:
                outcomes[key] = DeclarationInPlace(item) if answer["reuse"] else DeclarationNotRead(item)
            elif "not_read" in answer:
                quiet(DeclarationNotRead(item), tuple(map(text, json_list(answer["not_read"]))))
            elif "in_place" in answer:
                objects = tuple(map(text, json_list(answer["in_place"])))
                blob = tip.blobs.get(item.path)
                quiet(DeclarationInPlace(item), (*objects, blob) if blob else objects)
            else:
                groups.setdefault(tuple(map(text, json_list(answer["group"]))), []).append(key)
        return tuple(tuple(group) for group in groups.values())

    def _follow_source_groups(
            self, findings: tuple[HeldFinding, ...], tip: RepositoryTip,
            quiet: Callable[[DeclarationInPlace | DeclarationNotRead, tuple[str, ...]], None]
    ) -> tuple[tuple[str, ...], ...]:
        """Settle quiet outcomes without reading file contents. Group other findings by their source commits."""
        histories = self._source_histories(tuple(finding.finding_id for finding in findings))
        groups: dict[tuple[str, ...], list[str]] = {}
        for finding in findings:
            history = histories.get(finding.finding_id)
            if history is None or self._missing_file_rename_source(finding, tip) is not None:
                groups.setdefault((), []).append(finding.finding_id)
                continue
            if self._declaration_unread(finding):
                quiet(DeclarationNotRead(finding), ())
                continue
            recorded = finding.follow.commit if isinstance(finding.follow, FollowedDeclaration) else history.anchor_commit
            if not recorded:
                if history.judging:
                    groups.setdefault(history.judging[0], []).append(finding.finding_id)
                else:
                    quiet(DeclarationNotRead(finding), ())
                continue
            resolved = self._judged_from(((recorded, ""),))
            if isinstance(resolved, NoJudgedCommit) or resolved.commit != recorded:
                # A missing source or a symbolic reference needs a fresh read.
                groups.setdefault((recorded,), []).append(finding.finding_id)
                continue
            objects = (resolved.commit, tip.commit)
            if not self._read_ancestry(*objects):
                quiet(DeclarationNotRead(finding), objects)
            elif finding.path not in self._tree_changes(*objects):
                blob = tip.blobs.get(finding.path)
                quiet(DeclarationInPlace(finding), (*objects, blob) if blob else objects)
            else:
                groups.setdefault((resolved.commit,), []).append(finding.finding_id)
        return tuple(tuple(group) for group in groups.values())

    def _stored_follow(self, writer: style_reader.TicketWriter, results: FindingResults,
                       inputs: Mapping[str, object], view: str, presence: Mapping[str, tuple[bool, ...]],
                       tip: RepositoryTip, approved: Callable[[Path], bool]) -> dict[str, str]:
        """Read one cache view for all candidates. Rust checks the observed inputs together."""
        if not inputs:
            return {}
        requests = [{"id": key, "key": results.key(key, view),
                     "fingerprint": input_identity((refill_findings.FINDING_RESULT_VERSION, identity)),
                     "presence": presence.get(key, ())} for key, identity in inputs.items()]
        rows = json_object(_decision(writer, "follow-cache", self._follow_outcomes_only, requests))
        checks: list[dict[str, object]] = []
        proofs: dict[str, str] = {}
        for key, value in rows.items():
            row = json_object(value)
            proof = text(row["result"])
            proofs[key] = proof
            available = self._judgment_objects_available(tuple(map(text, json_list(row["objects"]))))
            approvals = cast(list[tuple[str, bool]], row["approvals"])
            answers = [(answer, approved(Path(path))) for path, answer in approvals] if available else []
            check: dict[str, object] = {"id": key, "available": available, "approvals": answers,
                                        "inputs": ["", ""], "witness": True}
            if available and view == "follow_unchanged":
                check["witness"] = self._read_ancestry(text(cast(object, json.loads(proof))), tip.commit)
            if available and view == "follow_quiet":
                quiet = cast(QuietFollowProof, self._decode_finding_proof(proof))
                try:
                    check["inputs"] = [quiet.site_inputs, self._quiet_follow_site_inputs(tip, quiet.explicit_paths, quiet.scope)]
                except GitReadFailed:
                    raise
                except LedgerError:
                    check["available"] = False
            checks.append(check)
        if not checks:
            return {}
        accepted = json_list(_decision(writer, "follow-reuse", checks))
        return {key: proofs[key] for key in map(text, accepted)}

    def _rust_maintained_follow(self, writer: style_reader.TicketWriter, finding_ids: tuple[str, ...],
                                tip: RepositoryTip, approved: Callable[[Path], bool]) -> DeclarationReading:
        self._refresh_site_rows()
        results = self._finding_results()
        versions = results.facts.source_versions()
        revision = self.revision()
        findings = {f.finding_id: f for f in self._requested_findings(finding_ids)}
        built = {f.finding_id: f for f in self.held_findings(HeldFindingsInState("built"))}
        catalog = input_identity(tuple((rule.rule_id, rule.blob, rule.judgment_identity, encode_proof(rule.reach))
                                       for rule in self._catalog))
        locale = self._search_locale()
        summary = self._follow_outcomes_only
        decisions: dict[Path, bool] = {}

        def observe(path: Path) -> bool:
            if path not in decisions:
                decisions[path] = approved(path)
            return decisions[path]

        identities = {key: self._follow_identity(f, tip, catalog, locale) for key, f in findings.items()}
        presence = {key: tuple(path in tip.blobs for path in self._file_rename_sources(f))
                    for key, f in findings.items() if f.kind == "rename"}
        results.prepare(finding_ids, "synced", self._judgment_objects_available)
        built_inputs = {key: (encode_proof(f), locale) for key, f in built.items()}
        cached_built = self._stored_follow(writer, results, built_inputs, "built", {}, tip, observe)
        saved = self._stored_follow(writer, results, identities, "synced", presence, tip, observe)
        outcomes: dict[str, DeclarationOutcome] = {}
        portable = {key: self._unchanged_follow_identity(f, tip, identities[key][0], catalog, locale)
                    for key, f in findings.items() if key not in saved}
        if summary:
            saved.update(self._stored_follow(writer, results, {key: identities[key] for key in portable},
                                             "follow_outcome", presence, tip, observe))
        for key, proof in saved.items():
            finding = findings[key]
            if summary:
                if proof == "in_place":
                    outcomes[key] = DeclarationInPlace(finding)
                elif proof == "not_read":
                    outcomes[key] = DeclarationNotRead(finding)
                else:
                    outcome = cast(DeclarationOutcome, self._decode_finding_proof(proof))
                    outcomes[key] = _follow_outcome_summary(replace(outcome, finding=finding))
                continue
            outcome, evidence, anchor, metadata = cast(tuple[DeclarationOutcome, SiteEvidence,
                FindingAnchor | NeedsJudgment, tuple[tuple[str, str], ...]], self._decode_finding_proof(proof))
            outcomes[key] = outcome
            self._follow_evidence[(finding, tip.commit)] = evidence
            self._finding_anchors[finding] = anchor
            if self.reader_source == style_config.ReaderSource.PYTHON:
                for path, blob in metadata:
                    items = results.facts.input_fact("finding_declarations", blob, 1)
                    if not isinstance(items, UnstoredFact):
                        self._declared_files[(tip.commit, path)] = cast(tuple[DeclaredItem, ...], self._decode_finding_proof(items))

        sources: dict[tuple[bool, str], dict[str, object]] = {}
        objects: dict[tuple[bool, str], tuple[str, ...]] = {}
        details: dict[tuple[bool, str], dict[str, object]] = {}

        def prepare(finding: HeldFinding, reads: dict[str, object], required: tuple[str, ...],
                    searches: tuple[tuple[str, str], ...], *, endpoint: bool = False) -> None:
            key = (endpoint, finding.finding_id)
            details[key] = reads
            objects[key] = required
            sources[key] = {"source": {"finding": finding.finding_id, "ticket": finding.ticket, "rule_blob": finding.rule_blob,
                "build_tickets": [finding.build_ticket.ticket] if isinstance(finding.build_ticket, BuildTicket) else [],
                "built": endpoint, "rule": finding.rule}, "searches": searches,
                "unchanged": reads.get("unchanged", False), "save_synced": reads.get("save_synced", True)}

        def quick(result: DeclarationInPlace | DeclarationNotRead, required: tuple[str, ...]) -> None:
            if not self._judgment_objects_available(required):
                for oid in required:
                    if not self._judgment_objects_available((oid,)):
                        _ = _git_bytes(self.repo, "cat-file", "-p", oid)
            outcomes[result.finding.finding_id] = result
            prepare(result.finding, {"unchanged": isinstance(result, DeclarationInPlace), "save_synced": False,
                                     "save_quiet": True, "approvals": [], "portable": False}, required, ())

        pending = tuple(f for key, f in findings.items() if key not in outcomes)
        if summary and pending:
            unchanged = self._stored_follow(writer, results, {f.finding_id: portable[f.finding_id] for f in pending},
                                            "follow_unchanged", presence, tip, observe)
            for key in unchanged:
                outcomes[key] = DeclarationInPlace(findings[key])
            pending = tuple(f for f in pending if f.finding_id not in unchanged)
            scoped = self._stored_follow(writer, results, {f.finding_id: portable[f.finding_id] for f in pending},
                                         "follow_quiet", presence, tip, observe)
            proofs = {key: cast(QuietFollowProof, self._decode_finding_proof(value)) for key, value in scoped.items()}
            groups = self._rust_follow_groups(pending, tip, proofs, outcomes, quick, revision)
            pending = tuple(findings[key] for group in groups for key in group)

        endpoints: dict[str, object] = {}
        if pending or built.keys() - cached_built.keys():
            rows = self._rust_follow_rows(pending, tip.commit, revision, observe, endpoints=endpoints)
            for finding, row in zip(pending, rows, strict=True):
                key = finding.finding_id
                reads = json_object(row["dependencies"])
                outcome = _rust_declaration_outcome(finding, row)
                outcomes[key] = _follow_outcome_summary(outcome) if summary else outcome
                anchor = self._finding_anchors[finding]
                if isinstance(anchor, FindingAnchor) and reads["changed"]:
                    self._changed_paths[(anchor.commit, tip.commit)] = frozenset(map(text, json_list(reads["changed"])))
                self._follow_evidence[(finding, tip.commit)] = _rust_site_evidence(row["site_evidence"])
                required, searches = self._follow_dependencies(reads)
                prepare(finding, reads, required, searches)
            for key, value in endpoints.items():
                if key not in cached_built:
                    reads = json_object(value)
                    required, searches = self._follow_dependencies(reads)
                    prepare(built[key], reads, required, searches, endpoint=True)

        if sources:
            _ = self._judgment_objects_available(tuple(dict.fromkeys(oid for group in objects.values() for oid in group)))
            for index, source in sources.items():
                source["available"] = self._judgment_objects_available(objects[index])
            # A missing blob prevents proof reuse. Other blobs still have valid declarations.
            if self.reader_source == style_config.ReaderSource.PYTHON:
                for (endpoint, _), reads in details.items():
                    if endpoint or not reads["save_synced"]:
                        continue
                    for path, blob in cast(dict[str, str], reads["metadata"]).items():
                        if (self._judgment_objects_available((blob,))
                                and isinstance(results.facts.input_fact("finding_declarations", blob, 1), UnstoredFact)):
                            items = self._declared_file(tip.commit, path).declared_items
                            results.facts.publish_input("finding_declarations", blob, 1, encode_proof(items))
        for endpoint in (False, True):
            batch = [source for (is_endpoint, _), source in sources.items() if is_endpoint == endpoint]
            if not batch:
                continue
            selected = json_object(_decision(writer, "follow-publication", batch))
            for key, value in selected.items():
                edges = tuple(tuple(map(text, json_list(edge))) for edge in json_list(value)) if value is not None else ()
                links = cast(tuple[tuple[str, str, str], ...], edges)
                reads = details[endpoint, key]
                if endpoint:
                    endpoints_read = tuple(_built_endpoint(json_object(item)) for item in json_list(reads["endpoints"]))
                    rename = endpoints_read[0].rename if endpoints_read else NoItemRename()
                    results.store(key, "built", built_inputs[key], endpoints_read, versions, links, objects[endpoint, key], (),
                                  crate=tip.crate(built[key].path), old_name=rename.old if isinstance(rename, ItemRename) else "",
                                  new_name=rename.new if isinstance(rename, ItemRename) else "",
                                  owner=encode_proof(rename.scope) if isinstance(rename, ItemRename) else "")
                    continue
                finding = findings[key]
                outcome = outcomes[key]
                approvals = tuple((path, value) for path, value in cast(list[tuple[str, bool]], reads["approvals"]))
                if reads["save_quiet"]:
                    if reads["unchanged"]:
                        results.store(key, "follow_unchanged", portable[key], tip.commit, versions,
                                      (("held_findings", key, ""), ("tickets", finding.ticket, "")), objects[endpoint, key], ())
                    else:
                        kind = "in_place" if isinstance(outcome, DeclarationInPlace) else "not_read"
                        results.store(key, "follow_outcome", identities[key], kind, versions, links, objects[endpoint, key], approvals)
                    if reads["portable"]:
                        scope_value = reads["scope"]
                        scope = None
                        if scope_value is not None:
                            mode, path = map(text, json_list(scope_value))
                            scope = (CellInputScope(mode), path)
                        explicit = tuple(map(text, json_list(reads["explicit"])))
                        ancestry = tuple(sorted(cast(dict[str, bool], reads["ancestry"]).items()))
                        quiet = QuietFollowProof(tip.commit, isinstance(outcome, DeclarationInPlace), ancestry, explicit,
                                                 scope, self._quiet_follow_site_inputs(tip, explicit, scope))
                        results.store(key, "follow_quiet", portable[key], quiet, versions, links, objects[endpoint, key], approvals)
                if reads["save_synced"]:
                    metadata = tuple(sorted(cast(dict[str, str], reads["metadata"]).items()))
                    results.store(key, "synced", identities[key],
                                  (outcome, self._follow_evidence[(finding, tip.commit)], self._finding_anchors[finding], metadata),
                                  versions, links, objects[endpoint, key], approvals, crate=tip.crate(finding.path))
        self._flush_refill_writes()
        return DeclarationReading(tip.commit, tuple(outcomes[key] for key in finding_ids))

    def _follow_dependencies(self, reads: dict[str, object]) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
        required = set(map(text, json_list(reads["objects"])))
        for commit in map(text, json_list(reads["trees"])):
            required.add(self._tip_group(self._tip(commit)))
        searches: set[tuple[str, str]] = set()
        for commit, name in cast(list[tuple[str, str]], reads.get("searches", [])):
            domain = self._search_domain(commit, ("*.rs",))
            required.add(domain.group)
            searches.add((domain.group, commit))
            if self.reader_source == style_config.ReaderSource.PYTHON:
                _ = self._indexed_files_naming(domain, commit, name, ("*.rs",))
        return tuple(sorted(required)), tuple(sorted(searches))

    def _maintained_declaration_groups(self, finding_ids: tuple[str, ...], tip: RepositoryTip,
                                       approved: Callable[[Path], bool]) -> DeclarationReading:
        results = self._finding_results()
        versions = results.facts.source_versions()
        findings = self._requested_findings(finding_ids)
        _ = self._built_renames(tip)
        results.prepare(finding_ids, "synced", self._judgment_objects_available)
        catalog = input_identity(tuple((rule.rule_id, rule.blob, rule.judgment_identity, encode_proof(rule.reach))
                                       for rule in self._catalog))
        locale = self._search_locale()
        outcomes: dict[str, DeclarationOutcome] = {}
        pending: dict[str, None] = {}
        for finding in findings:
            finding_id = finding.finding_id
            if self._missing_file_rename_source(finding, tip) is not None:
                pending[finding_id] = None
                continue
            identity = self._follow_identity(finding, tip, catalog, locale)
            if self._follow_outcomes_only:
                stored = results.load_follow_outcome(finding_id, identity, self._judgment_objects_available, approved)
                if isinstance(stored, UnstoredFact):
                    compact = results.load(finding_id, "follow_outcome", identity,
                                           self._judgment_objects_available, approved)
                    if isinstance(compact, StoredFindingProof):
                        stored = replace(compact, result=cast(str, json.loads(compact.result)))
                if isinstance(stored, UnstoredFact):
                    portable_identity = self._unchanged_follow_identity(finding, tip, identity[0], catalog, locale)
                    unchanged = results.load(finding_id, "follow_unchanged", portable_identity,
                                             self._judgment_objects_available, lambda _: False)
                    if (isinstance(unchanged, StoredFindingProof)
                            and self._read_ancestry(cast(str, json.loads(unchanged.result)), tip.commit)):
                        outcomes[finding_id] = DeclarationInPlace(finding)
                    else:
                        scoped = results.load(finding_id, "follow_quiet", portable_identity,
                                              self._judgment_objects_available, approved)
                        quiet = self._reuse_quiet_follow(scoped, finding, tip)
                        if quiet is None:
                            pending[finding_id] = None
                        else:
                            outcomes[finding_id] = quiet
                elif stored.result == "in_place":
                    outcomes[finding_id] = DeclarationInPlace(finding)
                elif stored.result == "not_read":
                    outcomes[finding_id] = DeclarationNotRead(finding)
                else:
                    outcome = cast(DeclarationOutcome, self._decode_finding_proof(stored.result))
                    outcomes[finding_id] = _follow_outcome_summary(replace(outcome, finding=finding))
                continue
            stored = results.load(finding_id, "synced", identity, self._judgment_objects_available, approved)
            if isinstance(stored, UnstoredFact):
                pending[finding_id] = None
                continue
            outcome, evidence, anchor, metadata = cast(tuple[DeclarationOutcome, SiteEvidence, FindingAnchor | NeedsJudgment,
                                                             tuple[tuple[str, str], ...]],
                                             self._decode_finding_proof(stored.result))
            outcomes[finding.finding_id] = outcome
            self._follow_evidence[(finding, tip.commit)] = evidence
            self._finding_anchors[finding] = anchor
            for path, blob in metadata:
                # Findings in one file share its declarations at this tip; read and decode them once.
                if self.reader_source == style_config.ReaderSource.RUST or (tip.commit, path) in self._declared_files:
                    continue
                items = results.facts.input_fact("finding_declarations", blob, 1)
                if not isinstance(items, UnstoredFact):
                    self._declared_files[(tip.commit, path)] = cast(tuple[DeclaredItem, ...], self._decode_finding_proof(items))
        if pending:
            approvals: dict[str, bool] = {}
            def observed_approval(path: Path) -> bool:
                answer = approved(path)
                approvals[str(path)] = answer
                return answer
            def store_quiet(outcome: DeclarationInPlace | DeclarationNotRead, objects: tuple[str, ...], *,
                            unchanged: bool = False) -> None:
                finding = outcome.finding
                identity = self._follow_identity(finding, tip, catalog, locale)
                kind = "in_place" if isinstance(outcome, DeclarationInPlace) else "not_read"
                if unchanged:
                    results.store(finding.finding_id, "follow_unchanged",
                                  self._unchanged_follow_identity(finding, tip, identity[0], catalog, locale),
                                  tip.commit, versions, (("held_findings", finding.finding_id, ""),
                                                         ("tickets", finding.ticket, "")), objects, ())
                else:
                    results.store(finding.finding_id, "follow_outcome", identity, kind,
                                  versions, self._finding_edges(finding), objects, tuple(approvals.items()))

            def quick(outcome: DeclarationInPlace | DeclarationNotRead, objects: tuple[str, ...]) -> None:
                if not self._judgment_objects_available(objects):
                    for object_id in objects:
                        if not self._judgment_objects_available((object_id,)):
                            _ = _git_bytes(self.repo, "cat-file", "-p", object_id)
                outcomes[outcome.finding.finding_id] = outcome
                store_quiet(outcome, objects, unchanged=isinstance(outcome, DeclarationInPlace))
                if len(outcomes) % FOLLOW_BATCH_SIZE == 0:
                    self._flush_refill_writes()

            def publish(outcome: DeclarationOutcome) -> None:
                finding = outcome.finding
                anchor = self.finding_anchor(finding)
                objects = tuple(sorted(self._finding_objects))
                outcomes[finding.finding_id] = _follow_outcome_summary(outcome) if self._follow_outcomes_only else outcome
                unchanged = (isinstance(outcome, DeclarationInPlace) and isinstance(anchor, FindingAnchor)
                             and finding.path not in self._changed_paths[(anchor.commit, tip.commit)])
                if isinstance(outcome, DeclarationInPlace | DeclarationNotRead):
                    if self._judgment_objects_available(objects) and (unchanged or self._follow_outcomes_only):
                        store_quiet(outcome, objects, unchanged=unchanged)
                        quiet = self._quiet_follow_read
                        if not unchanged and quiet is not None and quiet.reusable:
                            proof = QuietFollowProof(
                                tip.commit, isinstance(outcome, DeclarationInPlace), tuple(sorted(quiet.ancestry.items())),
                                quiet.explicit_paths, quiet.scope,
                                self._quiet_follow_site_inputs(tip, quiet.explicit_paths, quiet.scope))
                            results.store(finding.finding_id, "follow_quiet",
                                          self._unchanged_follow_identity(finding, tip, encode_proof(finding), catalog, locale),
                                          proof, versions, self._finding_edges(finding), objects, tuple(approvals.items()))
                    if self._follow_outcomes_only:
                        approvals.clear()
                        return
                evidence = self._follow_evidence[(finding, tip.commit)]
                metadata = tuple((path, tip.blobs[path]) for commit, path in sorted(self._finding_metadata)
                                 if commit == tip.commit and path in tip.blobs and tip.blobs[path] in self._finding_objects)
                if self._judgment_objects_available(objects):
                    for path, blob in metadata:
                        if self.reader_source == style_config.ReaderSource.RUST:
                            continue
                        if isinstance(results.facts.input_fact("finding_declarations", blob, 1), UnstoredFact):
                            results.facts.publish_input("finding_declarations", blob, 1,
                                                        encode_proof(self._declared_files[(tip.commit, path)]))
                    identity = self._follow_identity(finding, tip, catalog, locale)
                    results.store(finding.finding_id, "synced", identity,
                                  (outcome, evidence, anchor, metadata), versions, self._finding_edges(finding),
                                  objects, tuple(approvals.items()), crate=tip.crate(finding.path))
                approvals.clear()
            if self._follow_outcomes_only:
                candidates = tuple(finding for finding in findings if finding.finding_id in pending)
                groups = self._follow_source_groups(candidates, tip, quick)
                del findings
                self._flush_refill_writes()
                for group in groups:
                    for batch in batched(group, FOLLOW_BATCH_SIZE):
                        _ = self._compute_declaration_groups(batch, tip, observed_approval, publish)
                        self._release_declaration_sources(tip.commit)
                        self._tips[tip.commit] = tip
                        self._clear_site_proofs()
                        self._site_maps.clear()
                        self._outside_bodies.clear()
                        self._binding_proofs.clear()
                        self._declared_files.clear()
                        self._reader_blob_facts.clear()
                        self._reader_name_sites.clear()
            else:
                _ = self._compute_declaration_groups(tuple(pending), tip, observed_approval, publish)
        return DeclarationReading(tip.commit, tuple(outcomes[identity] for identity in finding_ids))

    @contextmanager
    def _finding_sources(self) -> Generator[None]:
        """Keep one finding's sources separate from all other findings."""
        if not self._maintaining_findings:
            yield
            return
        previous_objects, previous_searches = self._finding_objects, self._finding_searches
        previous_metadata = self._finding_metadata
        self._finding_objects = set()
        self._finding_searches = set()
        self._finding_metadata = set()
        try:
            yield
        finally:
            self._finding_objects, self._finding_searches = previous_objects, previous_searches
            self._finding_metadata = previous_metadata

    @contextmanager
    def _finding_calculation(self, finding: HeldFinding, tip: RepositoryTip) -> Generator[None]:
        """Record this finding's prepared sources and subsequent proof reads."""
        if not self._maintaining_findings:
            yield
            return
        with self._finding_sources():
            previous = self._quiet_follow_read
            try:
                if self._follow_outcomes_only:
                    history = self._finding_history(finding)
                    revisions = (history.anchor_commit, *(history.judging[0] if history.judging else ()))
                    if isinstance(finding.follow, FollowedDeclaration):
                        revisions = (*revisions, finding.follow.commit)
                    if all(re.fullmatch(r"[0-9a-f]{40}", commit) for commit in revisions if commit):
                        self._quiet_follow_read = QuietFollowRead(tip)
                        self._finding_objects.update(commit for commit in revisions if commit)
                for tree in (*(self._tip(commit) for commit in self._anchor_candidates(finding)), tip):
                    self._finding_objects.add(self._tip_group(tree))
                    blob = tree.blobs.get(finding.path, "")
                    if blob:
                        self._finding_objects.add(blob)
                yield
            finally:
                self._quiet_follow_read = previous

    def _compute_declaration_groups(self, finding_ids: tuple[str, ...], tip: RepositoryTip,
                                    approved: Callable[[Path], bool],
                                    publish: Callable[[DeclarationOutcome], None] = lambda _: None) -> DeclarationReading:
        findings = self._requested_findings(finding_ids)
        if findings and self._ticket_writer is not None and not self._maintaining_findings:
            rows = self._rust_follow_rows(findings, tip.commit, self.selection_revision(), approved)
            answers: list[DeclarationOutcome] = []
            try:
                for finding, row in zip(findings, rows, strict=True):
                    declaration = json_object(row["declaration"])
                    if declaration.get("evidence") == "outside_rename_not_proven" and not self._follow_outcomes_only:
                        if ("outside_rename" not in row
                                or isinstance(_rust_outside(row["outside_rename"]), NoOutsideEvidence)):
                            raise LedgerError(f"{finding.finding_id}: missing outside rename evidence")
                    answer = _rust_declaration_outcome(finding, row)
                    answers.append(_follow_outcome_summary(answer) if self._follow_outcomes_only else answer)
                    self._follow_evidence[(finding, tip.commit)] = _rust_site_evidence(row["site_evidence"])
            except (KeyError, ValueError, style_reader.ReaderError) as error:
                raise LedgerError(f"cannot decode cargo style finding declaration proofs: {error}") from error
            return DeclarationReading(tip.commit, tuple(answers))
        # A maintained read must also publish the per-finding object and search dependencies.
        self._prepare_sites(findings, tip)
        rust_files = frozenset(tip.rust_files)
        built = self._built_renames(tip)
        self._refresh_site_rows()
        groups: dict[str | int, list[tuple[int, HeldFinding]]] = {}
        for index, finding in enumerate(findings):
            with self._parsed_source_scope():
                anchor = self.finding_anchor(finding)
            # A finding without an anchor uses its input position as its group key.
            group_key = anchor.commit if isinstance(anchor, FindingAnchor) else index
            groups.setdefault(group_key, []).append((index, finding))
        outcomes: dict[int, DeclarationOutcome] = {}
        for commit, group in groups.items():
            for _path, members in groupby(group, key=lambda entry: entry[1].path):
                with self._parsed_source_scope():
                    for index, finding in members:
                        with self._finding_calculation(finding, tip):
                            outcome = self._declaration_outcome(self._held(finding.finding_id), tip, rust_files, approved,
                                                                built.renames, built.findings)
                            outcomes[index] = _follow_outcome_summary(outcome) if self._follow_outcomes_only else outcome
                            finding = outcome.finding
                            if (self._follow_outcomes_only
                                    and isinstance(outcome, DeclarationInPlace | DeclarationNotRead)):
                                publish(outcome)
                                continue
                            if isinstance(outcome, FindingSite):
                                evidence = outcome.evidence
                            elif isinstance(outcome, DeclarationMoved):
                                anchor = self.finding_anchor(finding)
                                evidence = (UnchangedSite(outcome.path, outcome.line, anchor)
                                            if isinstance(anchor, FindingAnchor) else anchor)
                            elif isinstance(outcome, DeclarationRemoved):
                                evidence = NeedsJudgment("no source site after proved declaration removal")
                            elif isinstance(outcome, DeclarationNotRead) and not self._finding_history(finding).judging:
                                # Existing untracked findings remain eligible for filing without historical carry.
                                evidence = FilingEligibleWithoutHistory(finding.path, finding.line)
                            elif isinstance(outcome, (DeclarationInPlace, DeclarationNotRead)):
                                evidence = self._site_proof(finding, tip.commit)
                            else:
                                evidence = NeedsJudgment("existing declaration proof refused this transition")
                            self._follow_evidence[(finding, tip.commit)] = evidence
                            publish(outcome)
            if isinstance(commit, str) and commit != tip.commit:
                self._release_declaration_commit(commit)
            if isinstance(commit, str):
                # A finished commit group commits its queued results; later groups do not hold them in memory.
                self._flush_refill_writes()
        self._flush_refill_writes()
        return DeclarationReading(tip.commit, tuple(outcomes[index] for index in range(len(findings))))

    @contextmanager
    def follow_outcomes(self) -> Generator[None]:
        """Read follow outcomes without retaining proof data for later filing checks."""
        if self._follow_outcomes_only:
            yield
            return
        with closing(sqlite3.connect("")) as index:
            _ = index.execute("PRAGMA cache_size=-2048")
            _ = index.execute("PRAGMA journal_mode=OFF")
            _ = index.execute("CREATE TABLE names (word_class TEXT, word TEXT, blob TEXT, "
                              + "PRIMARY KEY (word_class, word, blob)) WITHOUT ROWID")
            self._follow_words = index
            self._follow_source_facts = style_reader.SourceFactCache(index)
            self._follow_outcomes_only = True
            self._reader_indexed_blobs.clear()
            self._reader_missing_blobs.clear()
            self._named_files.clear()
            try:
                yield
            finally:
                self._follow_outcomes_only = False
                self._follow_words = None
                self._follow_source_facts = None
                self._follow_names_by_blob.clear()
                self._follow_bodies.clear()
                self._follow_body_bytes = 0
                self._quiet_follow_inputs.clear()
                if self._limit_tip_cache:
                    self._changed_paths.clear()
                self._clear_site_proofs()
                self._built_rename_evidence = {commit: evidence for commit, evidence in self._built_rename_evidence.items()
                                               if commit in self._built_rename_objects}
                self._site_maps.clear()
                self._outside_bodies.clear()
                self._binding_proofs.clear()
                self._declared_files.clear()
                self._reader_blob_facts.clear()
                self._reader_prepared_commits.clear()
                self._reader_name_sites.clear()
                self._reader_word_blobs.clear()
                self._reader_indexed_blobs.clear()
                self._reader_missing_blobs.clear()
                self._named_files.clear()
                self._follow_items.clear()

    def declaration_reading(self, finding_ids: Iterable[str], approved: Callable[[Path], bool]) -> DeclarationReading:
        """What follow_declarations writes for the findings at the synced tip; it writes nothing.

        approved tells whether the user approved the decision at a path.
        """
        ids = tuple(finding_ids)
        if self._use_finding_reader():
            return retry_on_change(lambda: self._proposal_declarations(ids, self.synced_commit(), approved)[0])
        with self.on_demand_tip_facts(), self._finding_observation():
            return self._declaration_reading(ids, self._synced_tip(), approved)

    def _use_finding_reader(self) -> bool:
        # Selection effects can read changes in their open transaction.
        # Each maintained reader records dependencies for the next refill.
        maintain = self._maintain_findings and not self._git_operation_depth
        return (not self._publishing_selection and not self._connection.in_transaction
                and (self._finding_source == style_config.ReaderSource.RUST
                     or self._ticket_writer is not None and not maintain))

    def _rust_follow_rows(self, findings: tuple[HeldFinding, ...], at: str, revision: int | None,
                          approved: Callable[[Path], bool], *,
                          recheck: tuple[Path, ...] = (),
                          endpoints: dict[str, object] | None = None,
                          changes: dict[str, object] | None = None) -> tuple[dict[str, object], ...]:
        ids = tuple(finding.finding_id for finding in findings)
        pins: dict[str, set[str]] = defaultdict(set)
        for finding in findings:
            pins[base_rule(finding.rule)].add(finding.rule_blob)
        for rule, pin in cast(list[tuple[str, str]], self._connection.execute(
            "SELECT DISTINCT rule,rule_blob FROM active_judgments "
            + f"WHERE {base_rule_sql('rule')} IN (SELECT value FROM json_each(?))", (json.dumps(list(pins)),)
        ).fetchall()):
            pins[base_rule(rule)].add(pin)

        locked = self._connection.in_transaction
        source = (_decision(self._ticket_writer, "search-follow", ids)
                  if locked and self._ticket_writer is not None else None)

        def follow(rules: Path, approvals: Path, pending: Sequence[str]) -> dict[str, object]:
            request: dict[str, object] = {
                "operation": "follow", "ids": pending, "tip": at, "rules": str(rules),
                "approvals": str(approvals), "outcomes_only": self._follow_outcomes_only, "revalidate": locked,
            }
            if endpoints is not None:
                request["maintain"] = True
            if source is not None:
                request["source"] = {"transaction": source}
            try:
                reply = _rule_request.read("ticket_snapshot", repo=str(self.repo), ledger=str(self.database),
                                           request=request)
            except OSError as error:
                raise CheckCouldNotRun(str(error)) from error
            if reply.get("status") == "changed":
                raise ChangedBeforeLock(text(reply["message"]))
            if endpoints is not None:
                endpoints.update(json_object(reply["built"]))
            if changes is not None:
                for key in ("moves", "renames", "removals", "reservations", "changed", "renamed"):
                    changes[key] = reply[key]
            return reply

        try:
            reply = style_finding.follow_proofs(self.repo, self.database, ids, self._catalog, pins, approved,
                                                recheck=recheck, follow=follow if self._ticket_writer is not None else None,
                                                scope="batch" if endpoints is not None or changes is not None else "rows",
                                                changed=ChangedBeforeLock)
        except (ChangedBeforeLock, CheckCouldNotRun):
            raise
        except style_reader.ReaderError as error:
            raise CheckCouldNotRun(f"cannot read cargo style finding declaration proofs: {error}") from error
        except (KeyError, ValueError) as error:
            raise LedgerError(f"cannot read cargo style finding declaration proofs: {error}") from error
        try:
            self._check_finding_reply(reply, revision)
        except KeyError as error:
            raise LedgerError(f"missing field in cargo style finding reply: {error}") from error
        if reply.tip != at:
            raise ChangedBeforeLock("the synced tip changed while Rust read declaration proofs; rerun")
        if self._ticket_writer is not None:
            self._refresh_site_rows()
            for finding, row in zip(findings, reply.rows, strict=True):
                self._finding_anchors[finding] = (_rust_finding_anchor(row) if row["status"] == "anchored"
                                                  else NeedsJudgment(text(row["reason"])))
        return reply.rows

    def _proposal_declarations(self, ids: tuple[str, ...], at: str,
                               approved: Callable[[Path], bool], *,
                               renamed: tuple[HeldFinding, ...] = (),
                               changes: dict[str, object] | None = None) -> tuple[DeclarationReading, Mapping[str, str]]:
        if not ids:
            return DeclarationReading(at, ()), {}
        revision = self.selection_revision()
        findings = self._requested_findings(ids)
        # Check the same proposals again under the lock. Rust can request any additional decisions.
        recheck = tuple(item.state.proposal for item in renamed if isinstance(item.state, Filed)) if changes is not None else ()
        rows = self._rust_follow_rows(findings, at, revision, approved, changes=changes, recheck=recheck)
        try:
            outcomes = tuple(_rust_declaration_outcome(finding, row) for finding, row in zip(findings, rows, strict=True))
            if self._follow_outcomes_only:
                outcomes = tuple(map(_follow_outcome_summary, outcomes))
            anchors = {finding.finding_id: _rust_finding_anchor(row).commit if row["status"] == "anchored" else ""
                       for finding, row in zip(findings, rows, strict=True)}
        except (KeyError, ValueError, style_reader.ReaderError) as error:
            raise LedgerError(f"cannot decode cargo style finding declaration proofs: {error}") from error
        return DeclarationReading(at, outcomes), anchors

    def _coordinate_commit(self, finding: HeldFinding) -> str:
        anchor = self.finding_anchor(finding)
        return anchor.commit if isinstance(anchor, FindingAnchor) else ""

    def follow_declarations(self, finding_ids: Iterable[str], at: str, approved: Callable[[Path], bool], *,
                            reading: DeclarationReading | None = None,
                            validate: Callable[[DeclarationReading], None] = lambda _: None) -> DeclarationReading:
        """Move each finding whose declaration moved to one other file, or whose item a built rename renamed, there,
        build each filed rename whose new name is declared and whose decision is approved, and withdraw each finding
        whose declaration is gone when it is unfiled or its file is gone.

        at is the synced tip of the caller's reading; when the synced tip is no longer at, the step refuses. A filed
        finding whose item is gone from its file stays filed. approved tells whether the user approved the decision
        at a path, and it is called again under the write lock. The plan comes before the write lock; if a row it read
        changes before the lock, the step starts again. A git failure stops before any write.

        The Mac gives saved answers, so before a step builds a rename, it asks natedev again directly before the write
        lock. When the caller already holds the write lock, the step does not ask, because other writers wait.

        Reuse reading for the first attempt. Under the lock, read only the findings this step writes.
        validate checks the plan against a selection reply before each write attempt.
        """
        ids = tuple(finding_ids)
        writer = self._ticket_writer
        if reading is not None and (reading.tip != at
                                    or tuple(item.finding.finding_id for item in reading.outcomes) != ids):
            raise LedgerError("the follow reading does not match the requested findings and tip")

        def moved_tip() -> LedgerError:
            return LedgerError(f"the synced tip moved from {at} since the declarations were read; rerun")

        def attempt() -> DeclarationReading:
            nonlocal reading
            if self.synced_commit() != at:
                raise moved_tip()
            tip = None if self._use_finding_reader() else self._tip(at)
            ticket_read = self._ticket_snapshot_available()
            revision = self.revision() if ticket_read and reading is None else None
            decisions: dict[Path, bool] = {}
            changes: dict[str, object] = {}

            def observe(path: Path) -> bool:
                answer = approved(path)
                decisions[path] = answer
                return answer

            if reading is None:
                check = observe if ticket_read else approved
                if tip is None:
                    plan, _ = self._proposal_declarations(ids, at, check, changes=changes if ticket_read else None)
                else:
                    with self._finding_observation():
                        plan = self._declaration_reading(ids, tip, check)
            else:
                plan, reading = reading, None
            validate(plan)
            moves: list[DeclarationMoved] = []
            follows: list[tuple[HeldFinding, UnchangedSite]] = []
            renames: list[DeclarationRenamed] = []
            removals: list[DeclarationRemoved] = []
            if writer is not None:
                if not changes:
                    commits = {item.finding.finding_id: anchor.commit for item in plan.outcomes
                               if isinstance(anchor := self._finding_anchors.get(item.finding), FindingAnchor)}
                    changes = json_object(_decision(writer, "follow-effects", encode_proof(plan.outcomes), commits))
                changed = tuple(plan.outcomes[number(index)] for index in json_list(changes["changed"]))
                renamed = tuple(plan.outcomes[number(index)].finding for index in json_list(changes["renamed"]))
                if not changed:
                    return plan
            else:
                moves = [item for item in plan.outcomes if isinstance(item, DeclarationMoved)]
                sites = [item for item in plan.outcomes if isinstance(item, FindingSite)]
                follows = [(item.finding, item.evidence) for item in sites if isinstance(item.evidence, UnchangedSite)]
                renames = [item for item in plan.outcomes if isinstance(item, DeclarationRenamed)]
                removals = [item for item in plan.outcomes if isinstance(item, DeclarationRemoved)]
                if not moves and not renames and not removals and not follows:
                    return plan
                changed = tuple(item for item in plan.outcomes
                                if isinstance(item, DeclarationMoved | DeclarationRenamed | DeclarationRemoved)
                                or isinstance(item, FindingSite) and isinstance(item.evidence, UnchangedSite))
                renamed = ()
            if (isinstance(approved, SavedApprovals) and not self._connection.in_transaction
                    and any(isinstance(item, DeclarationRenamed) for item in changed)):
                approved.ask_again()
            with self._write_transaction(immediate=True):
                if self.synced_commit() != at:
                    raise moved_tip()
                changed_ids = tuple(item.finding.finding_id for item in changed)
                anchors: Mapping[str, str]
                # Refill writes do not change the revision. A supplied reading has no revision.
                if revision is not None and self.revision() == revision:
                    if any(approved(path) != answer for path, answer in decisions.items()):
                        raise ChangedBeforeLock("the proposal decisions changed during follow; rerun")
                    current = DeclarationReading(at, changed)
                    anchors = {}
                elif tip is None or writer is not None:
                    current, anchors = self._proposal_declarations(
                        changed_ids, at, approved, changes=changes,
                        renamed=renamed if ticket_read else ())
                else:
                    current = self._declaration_reading(changed_ids, tip, approved)
                    anchors = {}
                validate(current)
                if current.outcomes != changed:
                    raise ChangedBeforeLock("the findings or their decisions changed while their declarations were read; rerun")
                if changes:
                    affected = tuple(map(text, json_list(changes.pop("reservations"))))
                    del changes["changed"], changes["renamed"]
                else:
                    affected = tuple(sorted({finding.build_ticket.ticket
                                             for finding in (*(item.finding for item in moves), *(finding for finding, _ in follows))
                                             if isinstance(finding.build_ticket, BuildTicket)}))
                if writer is not None:
                    active = cast(list[tuple[str, str]], _decision(writer, "follow-reservations", affected))
                    reservations: dict[str, TicketReservation] = {}
                    for id, state in active:
                        reply = json_object(_decision(writer, "reservation-open", id, state, "", []))
                        reservations[id] = self._decode_reservation(json_object(reply["plan"]))
                else:
                    reservations = {id: self.open_ticket_reservation(ticket) for id in affected
                                    if (ticket := self._ticket(id))["state"] in ("assigned", "checkpointed")}
                now = _now()

                def coordinate_commit(finding: HeldFinding) -> str:
                    if tip is None:
                        return anchors[finding.finding_id]
                    return self._coordinate_commit(finding)

                if changes:
                    self._apply_rust_ticket("follow", {"revision": self.revision(), "recorded_at": now, "tip": at, **changes})
                else:
                    _ = self._connection.executemany(
                        "UPDATE held_findings SET path=?,line=?,followed_from=?,followed_from_line=?,followed_from_commit=?,followed_at=?,updated_at=? WHERE finding_id=?",
                        [(item.path, item.line, item.finding.path, item.finding.line, coordinate_commit(item.finding), at, now, item.finding.finding_id)
                         for item in moves] + [(site.path, site.line, finding.path, finding.line, coordinate_commit(finding), at, now, finding.finding_id)
                                             for finding, site in follows],
                    )
                    # A person's reading was of an old build, so the new build clears it. A rename follows to its new
                    # declaration, in its own file too, so reopen checks that site and its line reads at the tip.
                    _ = self._connection.executemany(
                        "UPDATE held_findings SET state='built',person_read_by='',path=?,line=?,followed_from=?,followed_from_line=?,"
                        + "followed_from_commit=?,followed_at=?,built_at=CASE WHEN built_at='' THEN ? ELSE built_at END,updated_at=? WHERE finding_id=?",
                        [(item.path, item.line, item.finding.path, item.finding.line, coordinate_commit(item.finding), at, now, now, item.finding.finding_id)
                         for item in renames],
                    )
                    _ = self._connection.executemany(
                        "UPDATE held_findings SET state='withdrawn',declaration_gone_at=?,updated_at=? WHERE finding_id=?",
                        [(at, now, item.finding.finding_id) for item in removals],
                    )
                for id, previous in reservations.items():
                    self._check_publication_mutation(id)
                    self._refresh_reservation(self._ticket(id), previous)
                self._check_ticket_pipelines()
            return plan

        with self.on_demand_tip_facts():
            return retry_on_change(attempt)

    def _rust_marks(self, writer: style_reader.TicketWriter, operation: str, inputs: dict[str, object]) -> dict[str, object]:
        """Read and apply the marks under one write lock."""
        with self._proof_write():
            reply = json_object(_decision(writer, "finding-marks", {operation: inputs}))
            effects = json_list(reply["effects"])
            if effects:
                self._apply_rust_ticket("build-change", {"revision": self.revision(), "recorded_at": _now(), "effects": effects})
            return reply

    def _rust_build(self, operation: str, inputs: dict[str, object]) -> dict[str, object]:
        """Commit the checked effects together. A blocked rename keeps its evidence on refusal."""
        writer = self._ticket_writer
        if writer is None:
            raise LedgerError("the build reader needs the ticket extension")

        def attempt() -> dict[str, object]:
            if self._private_proof():
                reply: dict[str, object] = {"status": "full_proof"}
            else:
                selected = json_object(_decision(writer, "build-inputs", {operation: inputs}))
                if "effects" in selected:
                    return selected
                reply = selected if selected.get("status") == "full_proof" else self._proof_read("build_proof", inputs=selected)
            if reply.get("status") in ("binding_proof", "full_proof"):
                policy = str(Path(approved_renames.__file__).with_name("rename_policy.toml"))
                reply = self._proof_read("build", decision={operation: {**inputs, "policy": policy}})
            effects = [json_object(item) for item in json_list(reply["effects"])]
            ids: list[str] = []
            for effect in effects:
                row = json_object(next(iter(effect.values())))
                ids.append(text(row["identity"]))

            def rows() -> tuple[HeldFindingRow, ...]:
                return self._held_rows("WHERE h.finding_id IN (SELECT value FROM json_each(?))", (json.dumps(ids),))

            findings = rows() if ids else ()
            with self._proof_write():
                if (reply["revision"] != self.revision()
                        or (ids and (len(findings) != len(ids) or rows() != findings))):
                    raise ChangedBeforeLock("the findings changed before the build update")
                if effects:
                    self._apply_rust_ticket("build-change", {
                        "revision": reply["revision"], "recorded_at": _now(), "effects": effects,
                    })
            if "refusal" in reply:
                refusal.append(text(reply["refusal"]))
            return reply

        # Raise the refusal after the last attempt commits, because the evidence of the refusal stays in the ledger.
        refusal: list[str] = []
        checked = self._retry(attempt)
        if refusal:
            raise LedgerError(refusal[0])
        return checked

    def mark_built(self, finding_id: str) -> None:
        """Mark a filed finding built after a person checked that its change is in the code.

        The finding needs a merged build ticket, and a rename must be applied at that ticket's checkpoint.
        The git check runs before the write lock; if the finding or its ticket change before the lock, it starts again.
        """

        if self._ticket_writer is not None:
            _ = self._rust_build("mark_built", {"id": finding_id})
            return

        def merged_build_ticket(finding: HeldFinding) -> TicketRecord:
            """The finding's merged build ticket; refuses a finding that is not filed or has none."""
            if not isinstance(finding.state, Filed):
                raise LedgerError(f"{finding_id}: cannot mark a {held_state_name(finding.state)} finding built")
            if not isinstance(finding.build_ticket, BuildTicket):
                raise LedgerError(f"{finding_id}: no merged build ticket")
            ticket = self._ticket(finding.build_ticket.ticket)
            if ticket["state"] not in FINAL_TICKET_STATES:
                raise LedgerError(f"{finding_id}: build ticket {ticket['id']} still holds the finding")
            if ticket["state"] != "merged":
                raise LedgerError(f"{finding_id}: no merged build ticket")
            return ticket

        def attempt() -> None:
            finding = self._held(finding_id)
            if isinstance(finding.state, Built):
                return
            ticket = merged_build_ticket(finding)
            evidence = self._held_built_check(finding, ticket["checkpoint"])
            check = evidence.outcome
            if isinstance(check, OuterBindingBlocked | OuterBindingUnproved):
                self.record_rename_block(finding_id, check)
                raise LedgerError(f"{finding_id}: {check.reason}")
            if isinstance(check, RenameNotApplied):
                raise LedgerError(f"{finding_id}: rename not applied in {check.path} at {ticket['id']} checkpoint")
            with self._connection:
                _ = self._connection.execute("BEGIN IMMEDIATE")
                current = self._held(finding_id)
                if isinstance(current.state, Built):
                    return
                if current != finding or merged_build_ticket(current) != ticket:
                    raise ChangedBeforeLock(f"{finding_id}: the finding changed while it was marked built; rerun")
                # A person's reading was of the old build, so a new build clears it.
                now = _now()
                _ = self._connection.execute("DELETE FROM rename_dispositions WHERE finding_id=?", (finding_id,))
                _ = self._connection.execute("UPDATE held_findings SET state='built',person_read_by='',built_at=CASE WHEN built_at='' THEN ? ELSE built_at END,updated_at=? WHERE finding_id=?",
                                             (now, now, finding_id))

        return retry_on_change(attempt)

    def mark_unbuilt(self, names: tuple[str, ...], reading: ReadByPerson) -> tuple[str, ...]:
        """Release filed findings from merged proposal tickets after a person finds their changes absent."""
        if self._ticket_writer is not None:
            reply = self._rust_marks(self._ticket_writer, "mark_unbuilt", {"names": names, "by": reading.by})
            effect, = json_list(reply["effects"])
            return tuple(map(text, json_list(json_object(json_object(effect)["unbuilt"])["identities"])))
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            findings = self.named_held(names)
            for finding in findings:
                if not isinstance(finding.state, Filed):
                    raise LedgerError(f"{finding.finding_id}: cannot mark a {held_state_name(finding.state)} finding unbuilt")
                if not isinstance(finding.build_ticket, BuildTicket):
                    raise LedgerError(f"{finding.finding_id}: no merged build ticket")
                ticket = self._ticket(finding.build_ticket.ticket)
                if ticket["state"] not in FINAL_TICKET_STATES:
                    raise LedgerError(f"{finding.finding_id}: build ticket {ticket['id']} still holds the finding")
                if ticket["state"] != "merged" or ticket["kind"] != "proposal":
                    raise LedgerError(f"{finding.finding_id}: no merged build ticket")
            now = _now()
            _ = self._connection.executemany(
                "UPDATE held_findings SET build_ticket='',person_read_by=?,updated_at=? WHERE finding_id=?",
                [(reading.by, now, finding.finding_id) for finding in findings],
            )
        return tuple(finding.finding_id for finding in findings)

    def mark_built_at_merge(self, names: tuple[str, ...], merge: str, reading: PersonReading) -> tuple[BuiltAtMerge, ...]:
        """Mark filed findings built after a plain merge put their change in the code, with no build ticket.

        Each name is a finding id or a unique prefix of one. The merge must be on the synced branch and must not be
        older than the commit each finding was judged at. It must contain the checkpoint of each ticket that built or
        holds a finding, except a dropped ticket. The applied check runs at the merge. A rename that is not applied is
        refused. A finding that the check cannot prove needs a person's reading, and the row keeps it; a proven rename
        clears it. Every refusal comes before the write.
        The git work runs before the write lock. If the synced tip or a row that decides a finding changes before the
        lock, it starts again.
        """
        if self._ticket_writer is not None:
            reply = self._rust_build("mark_built_at_merge", {
                "names": names, "merge": merge, "by": reading.by if isinstance(reading, ReadByPerson) else None,
            })
            completed: list[BuiltAtMerge] = []
            for effect in map(json_object, json_list(reply["effects"])):
                row = json_object(effect["built"])
                person = text(row["person"])
                completed.append(BuiltAtMerge(text(row["identity"]), text(reply["commit"]),
                                              ReadByPerson(person) if person else NotReadByPerson()))
            return tuple(completed)
        try:
            commit = _git(self.repo, "rev-parse", "--verify", f"{merge}^{{commit}}")
        except CheckCouldNotRun as error:
            raise LedgerError(f"{merge}: no such commit") from error

        def attempt() -> tuple[BuiltAtMerge, ...]:
            tip = self.synced_commit()
            if not self._is_ancestor(commit, tip):
                raise LedgerError(f"{merge} is not on the synced branch at {tip[:7]}")
            identities = self._held_identities()
            finding_ids = sorted({self._named_finding(name, identities).finding_id for name in names})
            read = {finding_id: self._built_at_merge_rows(finding_id) for finding_id in finding_ids}
            for rows in read.values():
                if not isinstance(rows.finding.state, Filed):
                    raise LedgerError(f"{rows.finding.finding_id}: cannot mark a "
                                      + f"{held_state_name(rows.finding.state)} finding built")
                rows.refuse_open_build_ticket()
            built: list[BuiltAtMerge] = []
            for finding_id, rows in read.items():
                finding = rows.finding
                # A merge older than the finding's judgment cannot hold its change.
                judged = self._judged_from(rows.judging)
                if isinstance(judged, JudgedCommit) and judged.commit != commit and self._is_ancestor(commit, judged.commit):
                    raise LedgerError(f"{finding_id}: {merge} is older than {judged.commit[:7]}, where the finding was judged")
                self._refuse_merge_without_checkpoints(finding_id, rows.linked, commit, merge)
                evidence = self._held_built_check(finding, commit)
                check = evidence.outcome
                match check:
                    case OuterBindingBlocked():
                        self.record_rename_block(finding_id, check)
                        raise LedgerError(f"{finding_id}: {check.reason}")
                    case OuterBindingUnproved():
                        self.record_rename_block(finding_id, check)
                        raise LedgerError(f"{finding_id}: {check.reason}")
                    case AppliedInCode():
                        built.append(BuiltAtMerge(finding_id, commit, NotReadByPerson()))
                    case RenameNotApplied():
                        raise LedgerError(f"{finding_id}: rename not applied in {check.path} at {merge}")
                    case NoAppliedCheck():
                        if isinstance(reading, NotReadByPerson):
                            raise LedgerError(f"{finding_id}: {check.kind} has no applied check at {merge}; "
                                              + "pass --by after reading the code")
                        built.append(BuiltAtMerge(finding_id, commit, reading))
            with self._connection:
                _ = self._connection.execute("BEGIN IMMEDIATE")
                if self.synced_commit() != tip or any(self._built_at_merge_rows(finding_id) != rows
                                                      for finding_id, rows in read.items()):
                    raise ChangedBeforeLock(f"{', '.join(finding_ids)}: a finding or its tickets changed "
                                            + "while it was marked built; rerun")
                now = _now()
                for item in built:
                    by = item.reading.by if isinstance(item.reading, ReadByPerson) else ""
                    _ = self._connection.execute("DELETE FROM rename_dispositions WHERE finding_id=?", (item.finding_id,))
                    _ = self._connection.execute(
                        "UPDATE held_findings SET state='built',person_read_by=?,built_at=CASE WHEN built_at='' THEN ? ELSE built_at END,updated_at=? WHERE finding_id=?",
                        (by, now, now, item.finding_id),
                    )
            return tuple(built)

        return retry_on_change(attempt)

    def _held_identities(self) -> list[str]:
        return [row[0] for row in cast(list[tuple[str]], self._connection.execute("SELECT finding_id FROM held_findings").fetchall())]

    def _named_finding(self, name: str, identities: list[str]) -> HeldFinding:
        """The one held finding that name, a finding id or a unique prefix of one, names; refuses a name that is not one."""
        matches = [identity for identity in identities if identity.startswith(name)]
        if not matches:
            raise LedgerError(f"no finding {name}")
        if len(matches) > 1:
            raise LedgerError(f"{name} matches {len(matches)} findings")
        return self._held(matches[0])

    def _refuse_open_build_ticket(self, finding: HeldFinding) -> None:
        if isinstance(finding.build_ticket, BuildTicket):
            ticket = self._ticket(finding.build_ticket.ticket)
            _refuse_open_ticket(finding.finding_id, ticket["id"], ticket["state"])

    def _linked_tickets(self, finding: HeldFinding) -> tuple[LinkedTicket, ...]:
        """The tickets that built or hold the finding: its build ticket and each ticket whose finding ids list it."""
        build_ticket = finding.build_ticket.ticket if isinstance(finding.build_ticket, BuildTicket) else ""
        return tuple(cast(list[LinkedTicket], self._connection.execute(
            "SELECT id,state,checkpoint FROM tickets "
            + "WHERE id=? OR EXISTS(SELECT 1 FROM json_each(finding_ids) WHERE value=?) ORDER BY id",
            (build_ticket, finding.finding_id),
        ).fetchall()))

    def _built_at_merge_rows(self, finding_id: str) -> BuiltAtMergeRows:
        """The finding's held row, its linked tickets and its judging ticket, as they are now."""
        finding = self._held(finding_id)
        return BuiltAtMergeRows(finding, self._linked_tickets(finding), self._judging_ticket(finding.ticket))

    def _refuse_merge_without_checkpoints(self, finding_id: str, linked: tuple[LinkedTicket, ...], commit: str,
                                          merge: str) -> None:
        """Refuse a merge that does not contain the checkpoint of a linked ticket of the finding.

        A dropped ticket's checkpoint is not merged work, so it does not count.
        """
        for ticket, state, checkpoint in linked:
            if state != "dropped" and checkpoint and not self._is_ancestor(checkpoint, commit):
                raise LedgerError(f"{finding_id}: {merge} does not contain {ticket}'s checkpoint {checkpoint[:7]}")

    def named_held(self, names: Iterable[str]) -> tuple[HeldFinding, ...]:
        """The held findings that the names name, each once and in finding-id order; refuses a name that is not one."""
        if self._ticket_writer is not None:
            rows = cast(list[HeldFindingRow], _decision(self._ticket_writer, "build-inputs", {"named": tuple(names)}))
            return tuple(self._held_from(row) for row in rows)
        identities = self._held_identities()
        findings = {finding.finding_id: finding for finding in (self._named_finding(name, identities) for name in names)}
        return tuple(findings[finding_id] for finding_id in sorted(findings))

    def _restore_cells(self, findings: tuple[HeldFinding, ...]) -> list[tuple[str, str]]:
        tip = self._synced_tip()
        if self._ticket_writer is not None:
            definitions = self._ticket_definitions(list(dict.fromkeys(item.rule for item in findings)))
            rows = [(item.rule, item.path, definitions[item.rule].tier, definitions[item.rule].input_scope) for item in findings]
            return [(rule, path) for rule, path in cast(list[tuple[str, str]], _decision(
                self._ticket_writer, "finding-restore-cells", rows, tip.crate_dirs))]
        return sorted({(item.rule, _finding_cell(self._component_rule(item.rule), item.path, tip)) for item in findings})

    def _restore_held_findings(self, findings: tuple[HeldFinding, ...], detail: str) -> None:
        """Restore findings and newest waived cell judgments under the caller's write lock."""
        cells = self._restore_cells(findings)
        now = _now()
        _ = self._connection.executemany(
            "UPDATE held_findings SET state='unfiled',proposal='',build_ticket='',moved_from='',built_at='',updated_at=? WHERE finding_id=?",
            [(now, finding.finding_id) for finding in findings],
        )
        for rule, path in cells:
            newest = cast(list[tuple[int, Verdict]], self._connection.execute(
                "SELECT id,verdict FROM active_judgments WHERE rule=? AND path=? ORDER BY recorded_at DESC,id DESC LIMIT 1", (rule, path),
            ).fetchall())
            if newest and newest[0][1] == "waived":
                _ = self._connection.execute("UPDATE judgments SET verdict='held',verdict_detail=?,recorded_at=? WHERE id=?",
                                             (detail, now, newest[0][0]))

    def replace_held(self, finding_id: str, after: str, person: WaiveUndo = NO_WAIVE_UNDO) -> HeldFinding:
        """Correct a waived finding and hold it again, with its id and judging ticket."""
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            finding = self._held(finding_id)
            if self._ticket_writer is not None:
                attribution = (person.by,) if isinstance(person, WaiveUndoneBy) else ()
                detail = style_reader.json_text(_decision(self._ticket_writer, "finding-replace", finding_id, *attribution))
            else:
                if not isinstance(finding.state, Waived):
                    raise LedgerError(f"{finding_id}: cannot replace a {held_state_name(finding.state)} finding")
                if finding.waive_provenance == WaiveProvenance.LEDGER:
                    raise LedgerError(f"{finding_id}: cannot replace a ledger waive")
                if finding.waive_provenance == WaiveProvenance.PERSON:
                    raise LedgerError(f"{finding_id}: cannot replace a person's waived finding; use the person-attributed unwaive path")
                if isinstance(person, WaiveUndoneBy) and not person.by.strip():
                    raise LedgerError(f"{finding_id}: held replace --person requires a name")
                if finding.waive_provenance == WaiveProvenance.UNRECORDED and isinstance(person, NoWaiveUndo):
                    raise LedgerError(f"{finding_id}: unrecorded waive requires held replace --person <name>")
                detail = f"replaced waived finding {finding_id}"
                if isinstance(person, WaiveUndoneBy):
                    detail += f"; unwaived by {person.by}"
            if self._ticket_source is style_config.ReaderSource.RUST:
                self._apply_rust_ticket("replace-held", {
                    "identity": finding_id, "after": after, "person": person.by if isinstance(person, WaiveUndoneBy) else "",
                    "restore": {"cells": self._restore_cells((finding,)), "revision": self.revision(),
                                "recorded_at": _now(), "detail": detail},
                })
            else:
                self._restore_held_findings((finding,), detail)
                _ = self._connection.execute("UPDATE held_findings SET after=?,person_read_by='' WHERE finding_id=?", (after, finding_id))
                if isinstance(person, WaiveUndoneBy):
                    _ = self._connection.execute("UPDATE held_findings SET unwaived_by=? WHERE finding_id=?", (person.by, finding_id))
            self._check_ticket_pipelines()
        return self._held(finding_id)

    def unwaive_held(self, names: tuple[str, ...], person: WaiveUndoneBy) -> tuple[str, ...]:
        """Set waived findings back to unfiled, with no decision and no build ticket, and record who did it.

        Each name is a finding id or a unique prefix of one. A finding that an open ticket judged or builds, or whose
        rule text changed since it was judged, is refused; style_proposals.unwaive also refuses a finding that its
        declined decision waives again. Every refusal comes before the write. A cell whose newest judgment a decline
        set to waived is held again.
        """
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            findings = self.named_held(names)
            self._catalog = self._load_rules()
            definitions = {rule.rule_id: rule for rule in self._catalog}
            if self._ticket_writer is not None:
                pins: dict[str, set[str]] = defaultdict(set)
                for item in findings:
                    pins[base_rule(item.rule)].add(item.rule_blob)
                history = {key: (definition.blob, rule_catalog.historical_identities({definition.blob, *pins[key]}, definition))
                           for key, definition in definitions.items() if key in pins}
                _ = _decision(self._ticket_writer, "finding-restore-check",
                              [(item.finding_id, item.rule, item.rule_blob) for item in findings], history)
            else:
                for finding in findings:
                    if not isinstance(finding.state, Waived):
                        raise LedgerError(f"{finding.finding_id}: cannot unwaive a {held_state_name(finding.state)} finding")
                    # Filing skips such a finding, so it would stay unfiled.
                    if rule_changed_since_judged(finding, definitions):
                        raise LedgerError(f"{finding.finding_id}: rule changed since judged")
                    self._refuse_open_build_ticket(finding)
                    # An unfiled finding of an open ticket waits for that ticket, and a yield of its file deletes it.
                    judging = cast(list[tuple[str]], self._connection.execute(
                        "SELECT state FROM tickets WHERE id=? AND state IN ('assigned','checkpointed')", (finding.ticket,),
                    ).fetchall())
                    if judging:
                        raise LedgerError(f"{finding.finding_id}: {judging[0][0]} ticket {finding.ticket} still holds the finding")
            identities = tuple(finding.finding_id for finding in findings)
            detail = f"unwaived by {person.by}"
            if self._ticket_source is style_config.ReaderSource.RUST:
                self._apply_rust_ticket("unwaive-held", {
                    "identities": identities, "person": person.by,
                    "restore": {"cells": self._restore_cells(findings), "revision": self.revision(),
                                "recorded_at": _now(), "detail": detail},
                })
            else:
                self._restore_held_findings(findings, detail)
                _ = self._connection.executemany(
                    "UPDATE held_findings SET unwaived_by=? WHERE finding_id=?",
                    [(person.by, identity) for identity in identities],
                )
        return identities

    def return_to_filed(self, refilings: Mapping[str, PersonReading]) -> None:
        """Set built findings whose change is not in the code back to filed, with no build ticket.

        refilings maps each finding to who found the change not in the code: the applied check, or a person.
        A person's reading stays on the row after later changes.
        """
        if self._ticket_writer is not None and refilings:
            _ = self._rust_marks(self._ticket_writer, "return_to_filed", {
                identity: item.by if isinstance(item, ReadByPerson) else None for identity, item in refilings.items()
            })
            return
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            now = _now()
            for finding_id in sorted(refilings):
                if not isinstance(self._held(finding_id).state, Built):
                    raise LedgerError(f"{finding_id}: finding is not built")
                reading = refilings[finding_id]
                _ = self._connection.execute(
                    "UPDATE held_findings SET state='filed',build_ticket='',built_at='',updated_at=? WHERE finding_id=?", (now, finding_id),
                )
                if isinstance(reading, ReadByPerson):
                    _ = self._connection.execute(
                        "UPDATE held_findings SET person_read_by=? WHERE finding_id=?", (reading.by, finding_id),
                    )

    def record_person_applied(self, readings: Mapping[str, ReadByPerson]) -> None:
        """Record each person who read the code and found the change of a built finding in it; the findings stay built."""
        if self._ticket_writer is not None and readings:
            _ = self._rust_marks(self._ticket_writer, "record_person_applied", {identity: item.by for identity, item in readings.items()})
            return
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            now = _now()
            for finding_id in sorted(readings):
                if not isinstance(self._held(finding_id).state, Built):
                    raise LedgerError(f"{finding_id}: finding is not built")
                _ = self._connection.execute(
                    "UPDATE held_findings SET person_read_by=?,updated_at=? WHERE finding_id=?",
                    (readings[finding_id].by, now, finding_id),
                )

    def waive_held(self, finding_id: str, actor: WaiveActor) -> None:
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            finding = self._held(finding_id)
            if self._ticket_writer is not None:
                provenance, by, _ = self._actor_inputs(self._ticket_writer, actor, (), decline=False)
                if not _decision(self._ticket_writer, "finding-waive", finding_id, provenance, by):
                    return
            else:
                provenance, by = _waive_actor_record(actor)
                if isinstance(actor, WaiveByUnit) and actor.ticket != finding.ticket:
                    raise LedgerError(f"{finding_id}: ticket {actor.ticket} did not judge this finding; expected {finding.ticket}")
                # A unit cannot relabel an existing waive. A person's explicit waive protects it from replacement.
                if isinstance(finding.state, Withdrawn) or isinstance(finding.state, Waived) and isinstance(actor, WaiveByUnit):
                    return
            if self._ticket_source is style_config.ReaderSource.RUST:
                self._apply_rust_ticket("waive-held", {
                    "revision": self.revision(), "identities": (finding_id,), "recorded_at": _now(),
                    "provenance": provenance, "actor": by, "detail": "", "judgments": [],
                })
                return
            _ = self._connection.execute("UPDATE held_findings SET state='waived',built_at='',waive_provenance=?,waived_by=?,updated_at=? WHERE finding_id=?",
                                         (provenance, by, _now(), finding_id))

    def _reconcile_handoffs(self, tip: str, changes: list[str]) -> None:
        evidence: list[tuple[str, str, object]] = []
        merges: list[str] | None = None

        def apply() -> None:
            plan = cast(list[tuple[str, str, str, str]], self._handoff_plan({"reconcile": evidence}))
            for action, checkpoint, previous, commit in plan:
                if action == "merge":
                    with self._connection:
                        self._merge_handoff(checkpoint, commit)
                    changes.append(f"hand-off {checkpoint}: {previous} -> merged")

        try:
            for row in self.pending_handoffs():
                checkpoint = row["checkpoint"]
                fact: object = "outside"
                if self._is_ancestor(checkpoint, tip):
                    if merges is None:
                        merges = _git(self.repo, "rev-list", "--first-parent", "--reverse", "--merges", tip).splitlines()
                    fact = {"inside": self._merge_history(checkpoint, tip, merges)}
                evidence.append((checkpoint, row["state"], fact))
        except GitReadFailed:
            # Keep the earlier handoffs when a later Git read fails.
            if evidence:
                apply()
            raise
        if evidence:
            apply()

    def _reconcile_tickets(self, branch: str, tip: str, changes: list[str]) -> None:
        with self.git_operation(f"reconcile {branch}"):
            rows = cast(list[dict[str, str]], self._handoff_plan("open"))
            if not rows:
                return
            kinds = {row["unit"]: self.unit_row(row["unit"]).kind for row in rows if row["checkpoint"]}
            checks = self._handoff_plan({"candidates": (rows, kinds)})
            matches: list[str] = cast(list[str], self._pipeline_history(predecessors=checks)) if checks else []
            probes = cast(list[tuple[str, list[str], tuple[str, str]]], self._handoff_plan({"order": (rows, matches)}))
        evidence: list[dict[str, object]] = []
        for identity, peers, (probe, target) in probes:
            try:
                if probe == "branch":
                    result = _git_bytes(self.repo, "show-ref", "--verify", "--quiet", target,
                                        answers=GitExitAnswers(frozenset({0, 1})))
                    evidence.append({"branch": (identity, result.returncode)})
                else:
                    evidence.append({"ancestor": (identity, peers, self._is_ancestor(target, tip))})
            except GitReadFailed:
                if evidence:
                    self._apply_reconciliation(evidence, changes)
                with self.git_operation(f"ticket {identity} reconcile"):
                    raise
        self._apply_reconciliation(evidence, changes)

    def _apply_reconciliation(self, evidence: list[dict[str, object]], changes: list[str]) -> None:
        held: list[str] = []

        def actions() -> list[tuple[str, str]]:
            return cast(list[tuple[str, str]], self._handoff_plan({"actions": (evidence, held)}))

        plan = actions()
        for index in range(len(plan)):
            identity, action = plan[index]
            with self.git_operation(f"ticket {identity} reconcile"):
                if action == "drop":
                    self.ticket_drop(identity)
                    changes.append(f"ticket {identity}: assigned -> dropped")
                elif action == "merge":
                    result = self.ticket_merge(identity)
                    if isinstance(result, HeldReservationRelease):
                        changes.append(result.line)
                        held.append(identity)
                        plan = actions()
                        continue
                    changes.append(f"ticket {identity}: checkpointed -> merged")
                    if isinstance(result, MergedWithPendingHolderRelease):
                        changes.append(result.line)
                        result = result.not_built
                    changes.extend(not_built_line(self.repo, item) for item in result)
                elif action != "wait":
                    raise LedgerError(f"{identity}: invalid reconciliation action {action}")

    def reconcile(self, branch_point: str, style_branch: str) -> tuple[str, ...]:
        style_branch = "refs/heads/" + style_branch.removeprefix("refs/heads/")
        with self.git_operation(f"reconcile {style_branch}"):
            branch_tip = pushed_branch_point_tip(self.repo, branch_point)
            present = _git_bytes(self.repo, "show-ref", "--verify", "--quiet", style_branch, answers=GitExitAnswers(frozenset({0, 1})))
            style_tip = branch_tip if present.returncode == 1 else _git(self.repo, "rev-parse", "--verify", f"{style_branch}^{{commit}}")
        changes: list[str] = []
        if self._ticket_writer is not None:
            needs_sync = _decision(self._ticket_writer, "handoff", {"sync": style_branch}) is True
        else:
            sync = cast(list[tuple[str, str]], self._connection.execute("SELECT tip,style_branch FROM sync WHERE id=1").fetchall())
            needs_sync = not sync or sync[0][1] != style_branch
        if needs_sync:
            with self.git_operation(f"reconcile {style_branch}"):
                self.set_tip(style_tip, style_branch)
            changes.append(f"style branch {style_branch}")
        with self._connection:
            if self._ticket_source is style_config.ReaderSource.RUST:
                self._write_handoff({"branch_point": branch_point})
            else:
                _ = self._connection.execute("INSERT INTO reconciliation VALUES (1,?) ON CONFLICT(id) DO UPDATE SET branch_point=excluded.branch_point", (branch_point,))
        if self._ticket_writer is not None:
            with self.git_operation(f"reconcile {style_branch}"):
                self._reconcile_handoffs(branch_tip, changes)
            self._reconcile_tickets(style_branch, style_tip, changes)
        else:
            self._reconcile_python(branch_point, branch_tip, style_branch, style_tip, changes)
        changes.extend(release.line for release in self.release_merged_reservations())
        # Dropped tickets keep their saved records until release is confirmed.
        if self._ticket_writer is not None:
            release_ids = cast(list[str], _decision(self._ticket_writer, "handoff", "release"))
        else:
            held = cast(list[tuple[str]], self._connection.execute(
                "SELECT id FROM tickets WHERE state='dropped' AND reservation_session_dir!='' ORDER BY id").fetchall())
            release_ids = [id for (id,) in held]
        for id in release_ids:
            with self.git_operation(f"ticket {id} reconcile"):
                release = self.release_held_reservation(id)
            if release is not None:
                changes.append(release.line)
        return tuple(changes)

    def _reconcile_python(self, branch_point: str, branch_tip: str, style_branch: str, style_tip: str, changes: list[str]) -> None:
        with self.git_operation(f"reconcile {style_branch}"):
            pending = [(item["checkpoint"], item["state"]) for item in self.pending_handoffs()]
            for checkpoint, previous in pending:
                if self._is_ancestor(checkpoint, branch_tip):
                    with self._connection:
                        self._merge_handoff(checkpoint, self._first_merge(checkpoint, branch_point, branch_tip))
                    changes.append(f"hand-off {checkpoint}: {previous} -> merged")
        tickets = cast(list[tuple[str, str, str, str]], self._connection.execute(
            "SELECT id,branch,state,checkpoint FROM tickets WHERE state IN ('assigned','checkpointed') "
            + "ORDER BY state,unit,length(id),id",
        ).fetchall())
        with self.git_operation(f"reconcile {style_branch}"):
            predecessors = {id: self._ticket_merge_predecessors(self._ticket(id)) for id, _, _, _ in tickets}
            tickets.sort(key=lambda row: len(predecessors[row[0]]))
        pending_merges: set[str] = set()
        for id, branch, state, checkpoint in tickets:
            with self.git_operation(f"ticket {id} reconcile"):
                contained = state == "checkpointed" and self._is_ancestor(checkpoint, style_tip)
                if contained:
                    if not pending_merges.isdisjoint(predecessors[id]):
                        pending_merges.add(id)
                        continue
                    not_built = self.ticket_merge(id)
                    if isinstance(not_built, HeldReservationRelease):
                        pending_merges.add(id)
                        changes.append(not_built.line)
                        continue
                    changes.append(f"ticket {id}: checkpointed -> merged")
                    if isinstance(not_built, MergedWithPendingHolderRelease):
                        changes.append(not_built.line)
                        not_built = not_built.not_built
                    changes.extend(not_built_line(self.repo, item) for item in not_built)
                elif state == "assigned":
                    result = _git_bytes(self.repo, "show-ref", "--verify", "--quiet", branch, answers=GitExitAnswers(frozenset({0, 1})))
                    if result.returncode == 1:
                        self.ticket_drop(id)
                        changes.append(f"ticket {id}: assigned -> dropped")

    def summary(self) -> StyleLedgerSummary:
        return self.summary_of(self.rule_counts(WholeRepository()))

    def summary_of(self, repository_counts: tuple[RuleCounts, ...]) -> StyleLedgerSummary:
        if self._ticket_writer is not None:
            counts = [(r.tier, r.current, r.stale, r.open, r.awaiting_merge) for r in repository_counts]
            data, done, size, unknown, percent, stale = cast(
                tuple[tuple[int, int, str | None, str, str], int, int, int, float, int],
                _decision(self._ticket_writer, "summary", counts, [rule.tier for rule in self._catalog]))
            proposals, count, oldest, stamp, tip = data
            waiting = PendingHandoffs(count, datetime.fromisoformat(oldest)) if oldest is not None else NoPendingHandoffs()
            return StyleLedgerSummary(done, size, unknown, percent, stale, proposals, waiting,
                                      datetime.fromisoformat(stamp), self._tip(tip).commit)
        progress = tuple(rule for rule in repository_counts if rule.tier in ("A", "B", "C", "D"))
        total = sum(rule.total for rule in repository_counts)
        waiting_rows = self.pending_handoffs()
        waiting = PendingHandoffs(len(waiting_rows), datetime.fromisoformat(waiting_rows[0]["created_at"])) if waiting_rows else NoPendingHandoffs()
        proposals = cast(tuple[int], self._connection.execute("SELECT COUNT(DISTINCT proposal) FROM held_findings WHERE state='filed'").fetchone())[0]
        synced_at = self.synced_at()
        commit = self._synced_tip().commit
        return StyleLedgerSummary(
            sum(rule.complete for rule in progress), len(progress), sum(rule.tier == "unclassified" for rule in self._catalog),
            100.0 * sum(rule.current for rule in repository_counts) / total if total else 0.0,
            sum(rule.stale for rule in repository_counts), proposals, waiting, synced_at, commit,
        )

    def _refresh_sites(self, tip: RepositoryTip) -> None:
        before = self._connection.total_changes
        try:
            retry_on_change(lambda: self._refresh_candidate_sites(tip))
        finally:
            self._refill_changes += self._connection.total_changes - before

    def _candidate_snapshot(self, decision: dict[str, object]) -> dict[str, object]:
        request = {"operation": "candidates", "decision": decision}
        try:
            with _rule_request.session(_requirements(self._ticket_writer) if self._ticket_writer is not None else None):
                reply = _rule_request.read("ticket_snapshot", repo=str(self.repo), ledger=str(self.database), request=request)
        except (OSError, ValueError, style_reader.ReaderError) as error:
            raise LedgerError(str(error)) from error
        if reply.get("status") == "changed":
            raise ChangedBeforeLock(text(reply["message"]))
        return reply

    def _refresh_candidate_sites(self, tip: RepositoryTip) -> None:
        if self._ticket_writer is not None:
            facts = [(rule.rule_id, rule.blob, rule.tier, rule.candidates.kind if rule.candidates else "",
                      rule.pre_filter is not None) for rule in self._catalog]
            indices, selected, regex = cast(tuple[list[int], list[tuple[str, str]], bool],
                                            _decision(self._ticket_writer, "record-listing", facts))
            definitions = [self._catalog[index] for index in indices]
            checkout = Path(text(_decision(self._ticket_writer, "rule-checkout", str(self.repo), list(map(str, self._rule_checkouts)))))
            pins = tuple((name, blob) for name, blob in selected)
            tool = regex_tool_identity() if regex else ""
        else:
            definitions = [
                rule for rule in self._catalog
                if (rule.tier in ("B", "D") and rule.candidates is not None)
                or (rule.tier == "B" and rule.pre_filter is not None)
            ]
            checkout = self._rule_checkouts[-1] if self._rule_checkouts else self.repo
            pins = tuple(sorted((rule.rule_id, rule.blob) for rule in definitions))
            tool = regex_tool_identity() if any(rule.candidates is not None and rule.candidates.kind == "regex"
                                                 for rule in definitions) else ""
        catalog = json.dumps((str(checkout.resolve()), str(style_rules.NATE_STYLE_DIR.resolve())))
        observation = ListedSiteObservation(tip.commit, catalog, pins, tool)
        if self._ticket_writer is not None:
            previous = self._listed_site_observation
            retained = _decision(self._ticket_writer, "listing", asdict(observation),
                                 asdict(previous) if isinstance(previous, ListedSiteObservation) else None)
            if retained is not None:
                if retained == "legacy":
                    self._listed_site_observation = observation
                return
        else:
            markers = cast(list[tuple[str, str]], self._connection.execute(
                "SELECT rule,rule_blob FROM listed_rules WHERE tip=?", (tip.commit,),
            ).fetchall())
            if not definitions and not markers:
                return
            if self._listed_site_observation == observation and set(markers) == set(pins):
                return
            if set(markers) == set(pins) and isinstance(self._listed_site_observation, UnobservedListedSites):
                indexed = cast(tuple[int] | None, self._connection.execute(
                    "SELECT 1 FROM refill_candidates WHERE catalog=? LIMIT 1", (catalog,)).fetchone())
                if indexed is None:
                    # Keep a legacy successful listed view until its tip or rule inputs change.
                    self._listed_site_observation = observation
                    return
        if self._membership_source == style_config.ReaderSource.RUST:
            started = time.monotonic()
            snapshot = self._ticket_snapshot_available()
            listed = self._rust_listed_sites(tip, checkout, observation)
            rust_seconds = time.monotonic() - started
            with self._connection:
                if snapshot:
                    # The sites come from Git and the rule files, so another session's write does not change them.
                    _ = self._connection.execute("BEGIN IMMEDIATE")
                if listed is None:
                    self._listed_site_observation = observation
                    return
                self._store_listed_sites(tip, definitions, listed)
            self._listed_site_observation = observation
            self._compare_listed_sites(tip, definitions, catalog, listed, rust_seconds)
            return
        sites = self._python_listed_sites(tip, definitions, catalog)
        with self._connection:
            self._store_listed_sites(tip, definitions, sites)
        self._listed_site_observation = observation

    def _python_listed_sites(self, tip: RepositoryTip, definitions: Sequence[Rule], catalog: str) -> set[ListedSite]:
        """Enumerate every listing rule's sites at `tip` in Python; the fact cache it fills is committed."""
        # Pre-filter rules share the Rust and generator path universe.
        sites: set[ListedSite] = set()
        facts = RefillFacts(self._connection, str(self.git_common_directory(self.repo)), catalog,
                            rust=self._ticket_writer is not None)
        with self._connection:
            inputs = RefillInputs(self.repo, tip.tree, facts, reader_source=self.reader_source)
            ignored: list[str] = []
            for config in (".claude/config/berth.toml", "rustfmt.toml", ".rustfmt.toml"):
                if config in tip.blobs:
                    ignored.extend(_ignored_paths(_table(tomllib.loads(_git(self.repo, "show", f"{tip.commit}:{config}")))))
            for definition in definitions:
                if definition.candidates is None:
                    continue
                try:
                    enumeration = facts.enumerate(definition.rule_id, definition.candidates, inputs)
                except (SystemExit, re.error) as error:
                    raise LedgerError(f"{definition.rule_id}: {error}") from error
                if self._ticket_writer is not None:
                    reach = definition.reach.crate_dir.as_posix() if isinstance(definition.reach, MemberReach) else "."
                    rows = [(item.file, str(PurePosixPath(item.file))) for item in enumeration.candidates]
                    owners = json_list(_decision(self._ticket_writer, "record-site-paths",
                                                 [(raw, name, name in tip.blobs) for raw, name in rows],
                                                 ignored, tip.crate_dirs, reach))
                    for candidate, (_, path), owner in zip(enumeration.candidates, rows, owners, strict=True):
                        if owner is not None:
                            sites.add(ListedSite(definition.rule_id, path, text(owner), candidate.line, candidate.text))
                    continue
                for candidate in enumeration.candidates:
                    path = self._path(candidate.file)
                    if path not in tip.blobs or _is_ignored(path, tuple(ignored)):
                        continue
                    if isinstance(definition.reach, MemberReach) and not _under(path, definition.reach.crate_dir.as_posix()):
                        continue
                    sites.add(ListedSite(definition.rule_id, path, tip.crate(path), candidate.line, candidate.text))
            universe = set(tip.rust_files) | {site.path for site in sites}
            for definition in definitions:
                if definition.candidates is not None or definition.pre_filter is None:
                    continue
                paths = tuple(path for path in sorted(universe)
                              if not isinstance(definition.reach, MemberReach)
                              or _under(path, definition.reach.crate_dir.as_posix()))
                try:
                    candidates = facts.pre_filter(definition.rule_id, definition.pre_filter, inputs, paths)
                except re.error as error:
                    raise LedgerError(f"{definition.rule_id}: invalid pre_filter: {error}") from error
                for candidate in candidates:
                    sites.add(ListedSite(definition.rule_id, candidate.file, tip.crate(candidate.file),
                                         candidate.line, candidate.text))
            facts.finish()
        return sites

    def _compare_listed_sites(self, tip: RepositoryTip, definitions: Sequence[Rule], catalog: str,
                              listed: set[ListedSite], rust_seconds: float) -> None:
        """Append one line that compares the stored Rust sites with the Python enumeration at the same tip.

        nate, 2026-12-01, for membership=rust: "we should definitely measure and compare as we go".
        """
        started = time.monotonic()
        try:
            python = self._python_listed_sites(tip, definitions, catalog)
        except LedgerError as error:
            outcome = f"python failed: {error}"
            python_part = "python failed"
        else:
            if self._ticket_writer is None:
                python_only, rust_only = python - listed, listed - python
            else:
                def rows(sites: set[ListedSite]) -> list[tuple[str, str, str, int, str]]:
                    return [(site.rule, site.path, site.crate, site.line, site.text) for site in sites]

                request = RefillFacts(self._connection, "", catalog, rust=True).rust
                assert request is not None
                left, right = cast(list[list[tuple[str, str, str, int, str]]],
                                   request("lookup-membership", rows(python), rows(listed)))
                python_only = {ListedSite(*row) for row in left}
                rust_only = {ListedSite(*row) for row in right}
            outcome = ("same" if not python_only and not rust_only
                       else f"differ: {len(python_only)} only in python, {len(rust_only)} only in rust")
            python_part = f"python {len(python)} sites"
            if python_only or rust_only:
                differences = [f"python only {_site_line(site)}" for site in sorted(python_only, key=_site_order)]
                differences += [f"rust only {_site_line(site)}" for site in sorted(rust_only, key=_site_order)]
                with (self.database.parent / MEMBERSHIP_DIFFERENCES).open("a", encoding="utf-8") as log:
                    _ = log.write(f"tip {tip.commit}\n" + "".join(f"  {line}\n" for line in differences))
        python_seconds = time.monotonic() - started
        stamp = datetime.now(user_zone()).isoformat(timespec="seconds")
        line = (f"{stamp} tip {tip.commit[:10]} {python_part} {python_seconds:.2f} s "
                + f"rust {len(listed)} sites {rust_seconds:.2f} s {outcome}\n")
        with (self.database.parent / MEMBERSHIP_COMPARE).open("a", encoding="utf-8") as log:
            _ = log.write(line)

    def _rust_listed_sites(self, tip: RepositoryTip, checkout: Path,
                           observation: ListedSiteObservation) -> set[ListedSite] | None:
        """Read the sites at the given tip. Keep the previous listing if the inputs match."""
        pins = observation.pins
        if self._ticket_snapshot_available():
            previous = self._listed_site_observation
            reply = self._candidate_snapshot({"refresh_candidate_sites": {
                "checkout": str(checkout), "current": asdict(observation),
                "previous": asdict(previous) if isinstance(previous, ListedSiteObservation) else None,
            }})
            if reply["status"] in ("matching", "legacy", "empty"):
                return None
            listing = json_object(reply["listing"])
            if listing["tip"] != tip.commit or listing["pins"] != [list(pin) for pin in pins]:
                raise ChangedBeforeLock("the listed rules changed during refresh")
            sites: set[ListedSite] = set()
            for rule, _, path, line, source in map(json_list, json_list(listing["sites"])):
                sites.add(ListedSite(text(rule), text(path), tip.crate(text(path)), number(line), text(source)))
            return sites
        try:
            listed = style_reader.read_listed_rules(self.repo, self.database, checkout, tip.commit)
        except style_reader.ReaderError as error:
            raise LedgerError(f"cargo style sites: {error}") from error
        if listed.tip != tip.commit:
            raise LedgerError(f"cargo style sites listed tip {listed.tip}, but the refill reads {tip.commit}")
        if listed.rule_pins != dict(pins) or set(listed.sites) != set(listed.rule_pins):
            raise LedgerError(f"cargo style sites listed rules {sorted(listed.rule_pins.items())}, "
                              + f"but the refill reads {list(pins)}")
        return {ListedSite(rule, site.path, tip.crate(site.path), site.line, site.text)
                for rule, rows in listed.sites.items() for site in rows}

    def _store_listed_sites(self, tip: RepositoryTip, definitions: Sequence[Rule], sites: set[ListedSite]) -> None:
        """Replace the listed markers and sites of `tip`; the caller holds the transaction."""
        blobs = {rule.rule_id: rule.blob for rule in definitions}
        ordered = sorted(sites, key=lambda site: (site.rule, site.path, site.line, site.text))
        if self._ticket_source is style_config.ReaderSource.RUST:
            if not self._connection.in_transaction:
                _ = self._connection.execute("BEGIN IMMEDIATE")
            self._apply_rust_ticket("listed-sites", {
                "tip": tip.commit, "pins": [(rule.rule_id, rule.blob) for rule in definitions],
                "sites": [(site.rule, blobs[site.rule], site.path, site.line, site.text) for site in ordered],
            })
            return
        _ = self._connection.execute("DELETE FROM listed_rules WHERE tip=?", (tip.commit,))
        _ = self._connection.executemany(
            "INSERT INTO listed_rules(rule,rule_blob,tip) VALUES (?,?,?)",
            [(rule.rule_id, rule.blob, tip.commit) for rule in definitions],
        )
        _ = self._connection.executemany(
            "INSERT INTO listed_sites(rule,rule_blob,tip,path,line,text) VALUES (?,?,?,?,?,?)",
            [(site.rule, blobs[site.rule], tip.commit, site.path, site.line, site.text)
             for site in ordered],
        )

    def _rust_site_groups(self, rules: Sequence[str], tip: RepositoryTip) -> dict[str, list[ListedSite]]:
        def read() -> dict[str, list[ListedSite]]:
            reply = self._candidate_snapshot({"listed_sites": {"tip": tip.commit, "rules": rules}})
            if reply["revision"] != self.revision():
                raise ChangedBeforeLock("the listed sites changed during the read")
            groups: dict[str, list[ListedSite]] = {rule: [] for rule in rules}
            for rule, path, crate, line, source in map(json_list, json_list(reply["sites"])):
                groups[text(rule)].append(ListedSite(text(rule), text(path), text(crate), number(line), text(source)))
            return groups

        return self._retry(read)

    def _listed_sites(self, rule: str, tip: RepositoryTip) -> tuple[ListedSite, ...]:
        if self._ticket_snapshot_available():
            return tuple(self._rust_site_groups((rule,), tip)[rule])
        if self._ticket_writer is not None:
            sites = json_list(_decision(self._ticket_writer, "listed-sites", rule, tip.commit))
            return tuple(ListedSite(rule, text(path), tip.crate(text(path)), number(line), text(source))
                         for path, line, source in map(json_list, sites))
        rows = cast(list[tuple[str, int, str]], self._connection.execute(
            "SELECT path,line,text FROM listed_sites WHERE rule=? AND tip=? ORDER BY path,line,text",
            (rule, tip.commit),
        ).fetchall())
        return tuple(ListedSite(rule, path, tip.crate(path), line, text) for path, line, text in rows)

    def _listed_site_paths(self, rule: str) -> frozenset[str]:
        """The files that hold a listed site of the rule at the synced tip, the only files where record takes a tier B cell."""
        synced = self._synced_tip()
        self._refresh_sites(synced)
        return frozenset(site.path for site in self._listed_sites(rule, synced))

    def proposal_cells(self, ticket_id: str) -> tuple[ProposalCell, ...]:
        """Each rule and file cell of the proposal ticket that record takes at the synced tip.

        It uses record's own path checks: for example, a tier B rule has a cell only at a file that holds one of its
        listed sites, and a rule not in the catalog has none.
        """
        ticket = self._ticket(ticket_id)
        if self._ticket_writer is not None:
            writer = self._ticket_writer
            paths = cast(list[str], _decision(writer, "record-proposal", ticket_id, ticket["kind"], ticket["files"],
                                             [item["path"] for item in ticket["yielded"]]))
            self._catalog = self._load_rules()
            tip = self._tip(self.synced_commit(), facts=TipFacts.ON_DEMAND)
            metadata = [(item.input_scope, item.reach.crate_dir.as_posix() if isinstance(item.reach, MemberReach) else ".",
                         item.candidates is not None) for item in self._catalog]
            refresh, components = json_list(_decision(writer, "record-components", ticket["rules"], self._rule_facts(), metadata))
            if refresh:
                self._refresh_sites(self._synced_tip())
            accepted = cast(list[tuple[str, str]], _decision(writer, "record-proposal-cells", components, {
                "paths": paths, "commit": tip.commit, "crates": tip.crate_dirs, "rust": tip.rust_files,
                "files": [name for name in paths if name in tip.blobs], "rule": "", "scope": "", "tier": "",
                "reach": "", "listed": False, "declared": "", "verdict": "", "reads": None}))
            return tuple(ProposalCell(name, path) for name, path in accepted)
        if ticket["kind"] != "proposal":
            raise LedgerError(f"{ticket_id}: cells are for proposal tickets only")
        self._catalog = self._load_rules()
        tip = self._tip(self.synced_commit(), facts=TipFacts.ON_DEMAND)
        yielded = {yielded["path"] for yielded in ticket["yielded"]}
        cells: list[ProposalCell] = []
        for rule in ticket["rules"]:
            try:
                definition = self._component_rule(rule)
            except GitReadFailed:
                raise
            except LedgerError:
                continue
            for path in (path for path in ticket["files"] if path not in yielded):
                try:
                    self._check_cell_path(definition, path, tip)
                except CheckCouldNotRun:
                    # A git failure is not a refusal of the cell, so the phase is not written without its cells.
                    raise
                except LedgerError:
                    continue
                cells.append(ProposalCell(rule, path))
        return tuple(sorted(cells, key=lambda cell: (cell.rule, cell.path)))

    def rust_files(self, crate: str) -> tuple[str, ...]:
        tip = self._synced_tip()
        if self._ticket_writer is not None:
            return tuple(cast(list[str], _decision(self._ticket_writer, "rule-tree-crate", tip.crate_dirs, tip.rust_files, crate)))
        return tuple(path for path in tip.rust_files if tip.crate(path) == crate)

    def listed_sites(self, rule: str, crate: str | None = None) -> tuple[ListedSite, ...]:
        self._catalog = self._load_rules()
        if not any(definition.rule_id == rule for definition in self._catalog):
            raise LedgerError(f"unknown rule {rule}")
        tip = self._synced_tip()
        self._refresh_sites(tip)
        return tuple(site for site in self._listed_sites(rule, tip) if crate is None or site.crate == crate)

    def unclassified_rules(self) -> tuple[str, ...]:
        self._catalog = self._load_rules()
        return self._unclassified_rules()

    def _unclassified_rules(self) -> tuple[str, ...]:
        if self._ticket_writer is not None:
            return tuple(cast(list[str], _decision(self._ticket_writer, "rule-unclassified",
                                                    [(rule.rule_id, rule.tier) for rule in self._catalog])))
        return tuple(rule.rule_id for rule in self._catalog if rule.tier == "unclassified")

    def _selected_rule(self, writer: style_reader.TicketWriter, rule_id: str, *, component: bool) -> Rule:
        catalog = self._catalog
        if self._selection_catalog is not catalog:
            self._selection_catalog = catalog
            self._selected_rules.clear()
        key = (rule_id, component)
        if key not in self._selected_rules:
            rows = [(rule.rule_id, rule.tier, rule.candidates.surface if rule.candidates else "") for rule in catalog]
            index, tier = cast(tuple[int, Tier], _decision(writer, "rule-select", rule_id, component, rows))
            rule = catalog[index]
            self._selected_rules[key] = rule if rule.rule_id == rule_id else replace(rule, rule_id=rule_id, tier=tier)
        return self._selected_rules[key]

    def _rule(self, rule_id: str) -> Rule:
        if self._ticket_writer is not None:
            return self._selected_rule(self._ticket_writer, rule_id, component=False)
        catalog = self._catalog
        if isinstance(catalog, rule_catalog.Catalog):
            if rule_id not in catalog.classified:
                raise LedgerError(f"unknown rule {rule_id}")
            selected = catalog.classified[rule_id]
            if selected is None:
                raise LedgerError(f"unclassified rule {rule_id}")
            return selected
        rule = next((rule for rule in self._catalog if rule.rule_id == rule_id), None)
        if rule is None:
            raise LedgerError(f"unknown rule {rule_id}")
        if rule.tier == "unclassified":
            raise LedgerError(f"unclassified rule {rule_id}")
        return rule

    def _component_rule(self, rule_id: str) -> Rule:
        if self._ticket_writer is not None:
            return self._selected_rule(self._ticket_writer, rule_id, component=True)
        definition = self._rule(base_rule(rule_id))
        if rule_id.endswith("#uncovered"):
            catalog = self._catalog
            if isinstance(catalog, rule_catalog.Catalog):
                if rule_id not in catalog.uncovered:
                    raise LedgerError(f"unknown rule {rule_id}")
                return replace(catalog.uncovered[rule_id], rule_id=rule_id, tier="C")
            if definition.tier != "B" or definition.candidates is None or definition.candidates.surface != "partial":
                raise LedgerError(f"unknown rule {rule_id}")
            return replace(definition, rule_id=rule_id, tier="C")
        return definition

    def _path(self, path: str) -> str:
        candidate = PurePosixPath(path)
        if self._ticket_writer is not None:
            _ = _decision(self._ticket_writer, "record-paths", [path])
        elif candidate.is_absolute() or ".." in candidate.parts:
            raise LedgerError(f"path must be relative to the repository: {path}")
        return str(candidate)

    def _record_inputs(self, writer: style_reader.TicketWriter, definition: Rule, tip: RepositoryTip,
                       paths: tuple[str, ...], verdict: str, declared: str,
                       reads: tuple[str, ...] | None) -> tuple[str, str, list[str] | None, str]:
        listed = bool(_decision(writer, "record-listed", definition.tier, definition.candidates is not None))
        if listed:
            self._refresh_sites(self._synced_tip())
        reach = definition.reach.crate_dir.as_posix() if isinstance(definition.reach, MemberReach) else "."
        requested = set(paths)
        requested.update(str(PurePosixPath(name)) for name in reads or ())
        return cast(tuple[str, str, list[str] | None, str], _decision(writer, "record-inputs", {
            "rule": definition.rule_id, "scope": definition.input_scope, "tier": definition.tier,
            "reach": reach, "paths": paths, "commit": tip.commit, "crates": tip.crate_dirs,
            "rust": tip.rust_files, "files": sorted(requested.intersection(tip.blobs)),
            "listed": listed, "declared": declared, "verdict": verdict, "reads": reads,
        }))

    def _check_cell_path(self, definition: Rule, path: str, tip: RepositoryTip) -> None:
        """Refuse a cell that record does not take at the tip.

        It refuses a path outside the rule's reach, a tier with no judgment cells, and a path that the tier does not judge.
        """
        rule = definition.rule_id
        if isinstance(definition.reach, MemberReach) and not _under(path, definition.reach.crate_dir.as_posix()):
            raise LedgerError(f"{rule}: {path} is outside rule reach")
        if definition.tier in ("A", "E"):
            raise LedgerError(f"{rule}: tier {definition.tier} has no judgment cells in this phase")
        if definition.tier == "B":
            if path not in self._listed_site_paths(rule):
                raise LedgerError(f"{rule}: {path} holds no listed site at the synced tip")
            if path not in tip.blobs:
                raise LedgerError(f"{rule}: {path} is not a file at {tip.commit}")
        elif definition.tier == "D":
            paths = set(tip.rust_files)
            crates = {tip.crate(file) for file in tip.rust_files}
            if definition.candidates is not None:
                synced = self._synced_tip()
                self._refresh_sites(synced)
                sites = self._listed_sites(rule, synced)
                crates.update(site.crate for site in sites)
                paths.update(site.path for site in sites)
            if path not in crates and path not in paths:
                raise LedgerError(f"{rule}: {path} must name a crate, included Rust file or listed site")
        elif path not in tip.rust_files:
            raise LedgerError(f"{rule}: {path} is not an included Rust file")

    def _record_rule(self, rule: str) -> Rule:
        if self._ticket_writer is None:
            self._catalog = self._load_rules()
            return self._component_rule(rule)
        checkout = _decision(self._ticket_writer, "record-source", rule, str(self.repo), list(map(str, self._rule_checkouts)))
        self._loaded_catalog = UnloadedRuleCatalog()
        reply = _rule_request.read("rule_catalog", global_root=str(style_rules.NATE_STYLE_DIR.resolve()),
                                   repository=None if checkout is None else str(Path(text(checkout)).resolve()), names=[rule])
        self._catalog = rule_catalog.selected_rules(reply)
        try:
            return self._component_rule(rule)
        finally:
            self._loaded_catalog = UnloadedRuleCatalog()

    @staticmethod
    def _record_pin(writer: style_reader.TicketWriter, ticket: str, definition: Rule, rule_blob: str) -> str:
        rule = definition.rule_id
        request: dict[str, object] = {
            "ticket": ticket, "rule": rule, "supplied": rule_blob, "current": definition.blob,
            "identity": definition.judgment_identity, "history": {},
        }
        reply = json_object(_decision(writer, "pin", request))
        pins = set[str]()
        while "missing" in reply:
            # Another session can pin the ticket between two reads. Add its pin and ask again.
            missing = set(map(text, json_list(reply["missing"]))) - pins
            if not missing:
                raise LedgerError(f"{ticket}: {rule}: no identity for the ticket pin")
            pins |= missing
            request["history"] = rule_catalog.historical_identities(pins, definition)
            reply = json_object(_decision(writer, "pin", request))
        return text(reply["blob"])

    @contextmanager
    def _record_write(self, ticket: str, definition: Rule, path: str, rule_blob: str) -> Generator[int]:
        """Publish any verdict only while its ticket, pin and generation remain valid."""
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE")
            rule = definition.rule_id
            if self._ticket_writer is not None:
                _ = self._record_pin(self._ticket_writer, ticket, definition, rule_blob)
                # Read the revision under the lock: a write of another session is no reason to refuse the verdict.
                if not _decision(self._ticket_writer, "record-lock", ticket, path, self.revision()):
                    raise LedgerError(f"{ticket}: {path}: the write lock did not hold the ledger revision")
            else:
                _ = self._check_pin(ticket, rule, rule_blob)
                if self._connection.execute(
                    "SELECT 1 FROM ticket_yields WHERE ticket=? AND path=?", (ticket, path),
                ).fetchone():
                    raise LedgerError(f"{ticket}: {path} was yielded")
            if self._ticket_source is style_config.ReaderSource.RUST:
                self._ensure_rust_ticket("generation", (base_rule(rule), rule_blob))
            else:
                _ = self._connection.execute(
                    f"INSERT INTO rule_generations VALUES ({base_rule_sql(':rule')},:blob,0) ON CONFLICT(rule) DO NOTHING",
                    {"rule": rule, "blob": rule_blob})
            if self._ticket_writer is not None:
                generation = style_reader.json_integer(_decision(self._ticket_writer, "record-generation", base_rule(rule)))
            else:
                generation = cast(tuple[int], self._connection.execute(
                    f"SELECT generation FROM rule_generations WHERE rule={base_rule_sql(':rule')}", {"rule": rule}).fetchone())[0]
            yield generation

    def record(
        self, rule: str, path: str, commit: str, rule_blob: str, verdict: Verdict,
        detail: str = "", ticket: str = "", worker: str = "", *,
        input_scope: DeclaredInputScope | UndeclaredInputScope = UNDECLARED_INPUT_SCOPE,
        reads: Iterable[str] | NoReadFiles = NO_READ_FILES,
    ) -> None:
        removal = (bool(_decision(self._ticket_writer, "record-begin", verdict, input_scope == DeclaredInputScope.FILE,
                                  not isinstance(reads, NoReadFiles))) if self._ticket_writer is not None else verdict == "removed")
        if removal:
            _ = self.record_removed(rule, path, commit, rule_blob, detail, ticket, worker, input_scope=input_scope, reads=reads)
            return
        if self._ticket_writer is None and input_scope == DeclaredInputScope.FILE and verdict not in SCOPED_VERDICTS:
            raise LedgerError(f"{verdict}: file input scope requires clean, exception or held")
        definition = self._record_rule(rule)
        rule_blob = (self._record_pin(self._ticket_writer, ticket, definition, rule_blob)
                     if self._ticket_writer is not None else self._check_pin(ticket, rule, rule_blob))
        path = self._path(path)
        check = ""
        if self._ticket_writer is not None:
            _ = _decision(self._ticket_writer, "record-cell", ticket, rule, path)
        elif ticket and self._connection.execute("SELECT 1 FROM tickets WHERE id=?", (ticket,)).fetchone():
            owned = self._ticket(ticket)["cells"]
            if owned and [rule, path] not in owned:
                raise LedgerError(f"{ticket}: {rule} {path} is outside ticket cells")
        tip = self._tip(commit)
        if self._ticket_writer is not None:
            names = None if isinstance(reads, NoReadFiles) else tuple(reads)
            declared = "" if isinstance(input_scope, UndeclaredInputScope) else input_scope.value
            effective, policy, selected, check = self._record_inputs(self._ticket_writer, definition, tip, (path,), verdict, declared, names)
            scope = CellInputScope(effective)
            input_scope = DeclaredInputScope(policy)
            read_files: ReadFiles | NoReadFiles = NO_READ_FILES if selected is None else ReadFiles(tuple(selected))
        else:
            self._check_cell_path(definition, path, tip)
            scope = _cell_scope(definition, path, tip)
            if definition.tier == "B" and not path.endswith(".rs"):
                scope = CellInputScope.FILE
            file_scope_allowed = scope in (CellInputScope.CRATE, CellInputScope.MODULE) and path in tip.rust_files
            read_files = NO_READ_FILES
            if not isinstance(reads, NoReadFiles):
                if input_scope != DeclaredInputScope.RULE:
                    raise LedgerError("--reads requires --input-scope rule")
                if verdict not in SCOPED_VERDICTS:
                    raise LedgerError(f"{verdict}: --reads requires clean, exception or held")
                if not file_scope_allowed:
                    raise LedgerError(f"{rule}: {path}: --reads requires a crate or module cell of an included Rust file")
                read_files = ReadFiles(tuple(sorted({self._path(name) for name in reads})))
            if isinstance(input_scope, UndeclaredInputScope):
                if file_scope_allowed and verdict in SCOPED_VERDICTS:
                    raise LedgerError(
                        f"{rule}: {path}: say --input-scope file (the verdict rests on this file alone; "
                        + "it stays current when other files change) or --input-scope rule "
                        + "(the verdict rests on the rule's crate or module scope)")
                input_scope = DeclaredInputScope.RULE
            elif input_scope == DeclaredInputScope.FILE:
                if scope == CellInputScope.FILE:
                    input_scope = DeclaredInputScope.RULE
                elif not file_scope_allowed:
                    raise LedgerError(f"{rule}: {path}: file input scope requires an included Rust file, not a manifest or crate cell")
                else:
                    scope = _comparison_scope(input_scope, scope)
        fingerprint = (_read_fingerprint(tip, path, read_files) if isinstance(read_files, ReadFiles)
                       else self._fingerprint(tip, scope, path))
        with self._record_write(ticket, definition, path, rule_blob) as generation:
            if self._ticket_writer is not None:
                if check == "conflicts":
                    conflicts = self._holding_inputs(self._ticket_writer, definition, path, tip, rule_blob)
                    _ = _decision(self._ticket_writer, "record-conflicts", rule, path, conflicts)
                elif check == "live":
                    _ = _decision(self._ticket_writer, "finding-live", rule, path, tip.crate_dirs, definition.tier,
                                  definition.input_scope)
            elif verdict in ("clean", "held"):
                if verdict == "clean":
                    contradictions = self._same_input_open_findings(rule, path, tip, rule_blob)
                    if contradictions:
                        identities = ", ".join(contradictions)
                        raise LedgerError(f"{rule}: {path}: cannot record clean with open held rows: {identities}")
                if verdict == "held" and not self._open_cell_finding_ids(rule, path, tip.commit):
                    findings = self._cell_findings(rule, path, tip.commit)
                    inactive = "".join(f"\n{finding.finding_id}: {held_state_name(finding.state)}" for finding in findings)
                    raise LedgerError(
                        f"{rule}: {path}: cannot record held without a live held finding.{inactive}\n"
                        + "A waived finding is the user's decision and does not make a cell held; "
                        + "hold a new finding with held add first, or record waived when only waived findings remain.")
            self._save_judgment(rule, rule_blob, scope, fingerprint, path, tip.commit, verdict, detail, ticket, worker,
                                input_scope, json.dumps(read_files.paths if isinstance(read_files, ReadFiles) else None), generation)

    def _save_judgment(self, rule: str, blob: str, scope: CellInputScope, fingerprint: str, path: str, commit: str,
                       verdict: Verdict, detail: str, ticket: str, worker: str, declared: DeclaredInputScope,
                       reads: str, generation: int) -> None:
        now = _now()
        if self._ticket_source is style_config.ReaderSource.RUST:
            self._apply_rust_ticket("record", {
                "rule": rule, "blob": blob, "scope": scope, "fingerprint": fingerprint, "path": path, "commit": commit,
                "verdict": verdict, "detail": detail, "ticket": ticket, "worker": worker, "recorded_at": now,
                "declared": declared, "reads": reads, "generation": generation,
            })
            return
        update = "verdict=excluded.verdict,verdict_detail=excluded.verdict_detail,recorded_at=excluded.recorded_at,"
        if verdict != "removed":
            update += "declared_scope=excluded.declared_scope,read_files=excluded.read_files,"
        _ = self._connection.execute(
            'INSERT INTO judgments(rule,rule_blob,input_scope,input_fingerprint,path,"commit",verdict,verdict_detail,ticket,worker,recorded_at,declared_scope,read_files,generation) '
            + 'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(rule,path,"commit",rule_blob,input_scope,input_fingerprint,ticket,worker) '
            + "DO UPDATE SET " + update + "generation=excluded.generation",
            (rule, blob, scope, fingerprint, path, commit, verdict, detail, ticket, worker, now, declared, reads, generation),
        )

    def correct_clean_to_held(
        self, ticket: str, rule: str, path: str, *, mode: HeldCellCorrectionMode = HeldCellCorrectionMode.APPLY,
    ) -> CleanCellHeldCorrection:
        """Correct one merged ticket cell without changing its input evidence or ticket state."""
        path = self._path(path)
        with self._connection:
            _ = self._connection.execute("BEGIN IMMEDIATE" if mode == HeldCellCorrectionMode.APPLY else "BEGIN")
            if self._ticket_writer is not None:
                judgment_id, previous = cast(tuple[int, str | None], _decision(
                    self._ticket_writer, "record-correction", ticket, rule, path))
                if previous is not None:
                    return CleanCellHeldCorrection(ticket, rule, path, judgment_id, tuple(_json_strings(previous)),
                                                   HeldCellCorrectionState.ALREADY_CORRECTED)
            else:
                if self._ticket(ticket)["state"] != "merged":
                    raise LedgerError(f"{ticket}: clean-to-held correction requires a merged ticket")
                rows = cast(list[tuple[int, Verdict]], self._connection.execute(
                    "SELECT id,verdict FROM judgments WHERE ticket=? AND rule=? AND path=? "
                    + "ORDER BY recorded_at DESC,id DESC LIMIT 1", (ticket, rule, path)).fetchall())
                if not rows:
                    raise LedgerError(f"{ticket}: no recorded cell for {rule} {path}")
                judgment_id, verdict = rows[0]
                if verdict == "held":
                    event = cast(list[tuple[str]], self._connection.execute(
                        "SELECT finding_ids FROM held_cell_corrections WHERE judgment_id=?", (judgment_id,)).fetchall())
                    if event:
                        return CleanCellHeldCorrection(ticket, rule, path, judgment_id,
                                                       tuple(_json_strings(event[0][0])), HeldCellCorrectionState.ALREADY_CORRECTED)
                if verdict != "clean":
                    raise LedgerError(f"{ticket}: {rule} {path}: correction requires clean, found {verdict}")
            identities = self._open_cell_finding_ids(rule, path, self.synced_commit())
            if self._ticket_writer is not None:
                _ = _decision(self._ticket_writer, "record-correctable", ticket, rule, path, identities)
            elif not identities:
                raise LedgerError(f"{ticket}: {rule} {path}: cannot correct clean to held without open held rows")
            state = HeldCellCorrectionState.WOULD_CORRECT
            if mode == HeldCellCorrectionMode.APPLY:
                if self._ticket_source is style_config.ReaderSource.RUST:
                    self._apply_rust_ticket("correct", {
                        "judgment": judgment_id, "ticket": ticket, "rule": rule, "path": path,
                        "identities": json.dumps(identities), "now": _now(),
                    })
                else:
                    _ = self._connection.execute("UPDATE judgments SET verdict='held' WHERE id=?", (judgment_id,))
                    _ = self._connection.execute(
                        "INSERT INTO held_cell_corrections "
                        + "(judgment_id,ticket,rule,path,old_outcome,new_outcome,finding_ids,corrected_at) "
                        + "VALUES (?,?,?,?,'clean','held',?,?)",
                        (judgment_id, ticket, rule, path, json.dumps(identities), _now()))
                state = HeldCellCorrectionState.CORRECTED
            return CleanCellHeldCorrection(ticket, rule, path, judgment_id, identities, state)

    def record_removed(
        self, rule: str, path: str, commit: str, rule_blob: str, detail: str, ticket_id: str, worker: str, *,
        input_scope: DeclaredInputScope | UndeclaredInputScope = UNDECLARED_INPUT_SCOPE,
        reads: Iterable[str] | NoReadFiles = NO_READ_FILES,
    ) -> RemovedCell:
        """Close a ticket cell whose file the ticket's own commits deleted, or a commit under its start deleted; the row
        keeps the commit that deleted it.

        Own commits are the first-parent commits from the ticket's start to commit, as `checkpoint_restamps` reads them.
        The deleting commit is the newest first-parent commit whose diff against its first parent deletes the path, and it
        must be an own commit that is not a merge: a merge that only brings in other work deletes nothing in that diff,
        and a delete that a merge brings in is not the ticket's. Commits of other work that changed the file before the
        delete do not matter. With no own delete, a path that is not in the tree at the start keeps the newest commit
        under the start that deleted it. It refuses a ticket the ledger does not hold, a cell outside the ticket, a ticket
        with no start, a commit not under the start, a folder at the start (a crate folder included), a path still in the
        tree at commit, a path whose newest delete is a merge, and a path that no commit deleted. The git reads run before
        the write lock; under it, a yield of the path refuses as in record.
        """
        if self._ticket_writer is not None:
            _ = _decision(self._ticket_writer, "record-begin", "removed", input_scope == DeclaredInputScope.FILE,
                          not isinstance(reads, NoReadFiles))
        else:
            if input_scope == DeclaredInputScope.FILE:
                raise LedgerError("removed: file input scope requires clean, exception or held")
            if not isinstance(reads, NoReadFiles):
                raise LedgerError("removed: --reads requires clean, exception or held")
        definition = self._record_rule(rule)
        rule_blob = (self._record_pin(self._ticket_writer, ticket_id, definition, rule_blob)
                     if self._ticket_writer is not None else self._check_pin(ticket_id, rule, rule_blob))
        path = self._path(path)
        if self._ticket_writer is not None:
            base = style_reader.json_text(_decision(self._ticket_writer, "record-removed", ticket_id, rule, path))
        else:
            ticket = self._ticket(ticket_id)
            if (rule, path) not in self._ticket_cells(ticket):
                raise LedgerError(f"{ticket_id}: {rule} {path} is outside ticket cells")
            base = ticket["base"]
            if not base:
                raise LedgerError(f"{ticket_id}: no start commit, so its own commits are not known")
        commit = _git(self.repo, "rev-parse", "--verify", f"{commit}^{{commit}}")
        if self._ticket_writer is not None:
            deleting = style_reader.json_text(self._history(self._ticket_writer, {"deleted": {
                "ticket": ticket_id, "base": base, "end": commit, "path": path}}))
        else:
            if not self._is_ancestor(base, commit):
                raise LedgerError(f"{ticket_id}: {commit[:7]} is not under the ticket's start {base[:7]}")
            at_start = self._file_at(base, path)
            if isinstance(at_start, Folder):
                raise LedgerError(f"{path}: not a file at the ticket's start {base[:7]}")
            if not isinstance(self._file_at(commit, path), MissingFile):
                raise LedgerError(f"{path}: still in the tree at {commit[:7]}")
            removing = _git(self.repo, "log", "--first-parent", "--diff-merges=first-parent", "--diff-filter=D", "--no-renames",
                            "--no-patch", "--format=%H %P", "-n", "1", commit, "^" + base, "--", path).split()
            if removing:
                deleting = removing[0]
                if len(removing) > 2:
                    raise LedgerError(f"{path}: merge {deleting[:7]} deletes it, not a commit of {ticket_id}'s own")
            elif isinstance(at_start, MissingFile):
                # A refill read the cell at a synced tip before the delete; the commit under the start that deleted it ends it.
                deleting = _git(self.repo, "log", "--diff-filter=D", "--no-renames", "--no-patch", "--format=%H", "-n", "1",
                                base, "--", path).strip()
                if not deleting:
                    raise LedgerError(f"{path}: not a file at the ticket's start {base[:7]}, and no commit deletes it")
            else:
                raise LedgerError(f"{path}: no commit of {ticket_id}'s own deletes it")
        if self._ticket_writer is not None:
            scope = CellInputScope(text(_decision(self._ticket_writer, "record-deletion-scope", definition.tier,
                                                definition.input_scope, path, self._tip(deleting).crate_dirs)))
        else:
            scope = _cell_scope(definition, path, self._tip(deleting))
        with self._record_write(ticket_id, definition, path, rule_blob) as generation:
            # A removed row has no inputs. No tip matches its empty fingerprint.
            self._save_judgment(rule, rule_blob, scope, "", path, deleting, "removed", detail, ticket_id, worker,
                                DeclaredInputScope.RULE, json.dumps(None), generation)
        return removed_cell(ticket_id, rule, path, deleting)

    def latest_held_judgments(self) -> dict[tuple[str, str], str]:
        """Return judgment commits for cells whose latest verdict is held."""
        if self._ticket_writer is not None:
            held = cast(list[tuple[str, str, str]], _decision(self._ticket_writer, "record-latest-held"))
            return {(rule, path): commit for rule, path, commit in held}
        rows = cast(list[tuple[str, str, str]], self._connection.execute(
            'SELECT j.rule,j.path,j."commit" FROM active_judgments j WHERE j.verdict=\'held\' '
            + 'AND j.id=(SELECT latest.id FROM active_judgments latest WHERE latest.rule=j.rule AND latest.path=j.path '
            + 'ORDER BY latest.recorded_at DESC,latest.id DESC LIMIT 1)',
        ).fetchall())
        return {(rule, path): commit for rule, path, commit in rows}

    def write_workspace_lint(self, target: dict[str, object], tool: LintTool, passed: bool,
                             diagnostics: dict[str, int], inputs: dict[str, object]) -> None:
        with self._connection:
            if not self._connection.in_transaction:
                _ = self._connection.execute("BEGIN IMMEDIATE")
            self._apply_rust_ticket("lint", {
                "tip": target["tip"], "tree": target["tree"], "tool": tool, "config": inputs["config_hash"],
                "passed": passed, "diagnostics": diagnostics, "pins": inputs["rule_blobs"],
            })

    def lint_record(self, tip: str, tool: LintTool, passed: bool, diagnostics: dict[str, int]) -> None:
        if self._ticket_writer is not None:
            snapshot = self._tip(tip, facts=TipFacts.ON_DEMAND)
            inputs = self._ticket_coverage(lint={"commit": snapshot.commit, "tool": tool, "diagnostics": diagnostics})
            with self._connection:
                if not self._connection.in_transaction:
                    _ = self._connection.execute("BEGIN IMMEDIATE")
                self.write_workspace_lint({"tip": snapshot.commit, "tree": snapshot.tree}, tool, passed, diagnostics, inputs)
            return
        if any(count < 0 for count in diagnostics.values()):
            raise LedgerError("diagnostic counts must be nonnegative")
        snapshot = self._tip(tip)
        self._catalog = self._load_rules()
        rule_blobs = {
            rule.rule_id: rule.blob for rule in self._catalog
            if rule.tier == "A" and style_rules.parse_frontmatter(rule.path)["mechanism"][0] == tool
        }
        config = _config_hash(self.repo, snapshot, tool)
        counts = json.dumps(diagnostics, sort_keys=True)
        pins = json.dumps(rule_blobs, sort_keys=True)
        with self._connection:
            _ = self._connection.execute(
                "INSERT INTO lint_runs(tip,tree,tool,scope,config_hash,passed,diagnostics_json,rule_blobs_json) VALUES (?,?,?,'workspace',?,?,?,?) "
                + "ON CONFLICT(tree,tool,scope,config_hash) DO UPDATE SET tip=excluded.tip,passed=excluded.passed,diagnostics_json=excluded.diagnostics_json,rule_blobs_json=excluded.rule_blobs_json",
                (snapshot.commit, snapshot.tree, tool, config, int(passed), counts, pins),
            )

    def _judgments(self, rule: str, path: str) -> tuple[Judgment, ...]:
        rows = cast(list[tuple[str, str, str, Verdict, str, str, str, str]], self._connection.execute(
            'SELECT rule_blob,input_fingerprint,"commit",verdict,input_scope,declared_scope,read_files,ticket FROM active_judgments '
            + "WHERE rule=? AND path=? ORDER BY recorded_at DESC,id DESC", (rule, path),
        ).fetchall())
        return tuple(Judgment(blob, fingerprint, commit, verdict, CellInputScope(scope), DeclaredInputScope(declared), _read_files(reads), ticket)
                     for blob, fingerprint, commit, verdict, scope, declared, reads, ticket in rows)

    def _rows_after_removals(self, rows: tuple[Judgment, ...], tip: str,
                             at_tip: Callable[[str], bool] | None = None) -> tuple[Judgment, ...]:
        """The rows, newest first, that can judge the file at the path in tip.

        A removed row in tip ends the cell: a file at the path after it is a new cell. So the removed rows in tip go, and
        so does each row whose commit is not under every one of them, whenever it was recorded. A removed row outside tip
        stays.
        """
        if self._ticket_writer is not None:
            evidence = [(row.commit, row.verdict) for row in rows]
            checks: list[tuple[str, bool]] = []
            known: dict[str, dict[str, bool]] = {}
            while True:
                answer = json_object(_decision(self._ticket_writer, "rule-survivors", evidence, checks, known))
                if "removals" in answer:
                    for commit in cast(list[str], answer["removals"]):
                        try:
                            present = self._is_ancestor(commit, tip) if at_tip is None else at_tip(commit)
                        except GitReadFailed:
                            raise
                        except LedgerError:
                            present = False
                        checks.append((commit, present))
                    continue
                if "retained" in answer:
                    return tuple(rows[index] for index in cast(list[int], answer["retained"]))
                removal, target = cast(tuple[str, str], answer["ancestor"])
                try:
                    after = self._is_ancestor(removal, target)
                except GitReadFailed:
                    raise
                except LedgerError:
                    after = False
                known.setdefault(target, {})[removal] = after
        removals: set[str] = set()
        for row in rows:
            if row.verdict == "removed":
                try:
                    ancestor = self._is_ancestor(row.commit, tip) if at_tip is None else at_tip(row.commit)
                    if ancestor:
                        removals.add(row.commit)
                except GitReadFailed:
                    raise
                except LedgerError:
                    pass

        def after_removals(row: Judgment) -> bool:
            if row.verdict == "removed" and row.commit in removals:
                return False
            try:
                return all(self._is_ancestor(removal, row.commit) for removal in removals)
            except GitReadFailed:
                raise
            except LedgerError:
                return False

        return tuple(row for row in rows if after_removals(row))

    def _state_in_rust(self, writer: style_reader.TicketWriter, rule: Rule, path: str, tip: RepositoryTip,
                       reads: CellTipReads | None, at_tip: Callable[[str], bool],
                       rows: tuple[Judgment, ...]) -> tuple[CellState, str]:
        def evidence(row: Judgment) -> dict[str, object]:
            return {"verdict": row.verdict, "policy": row.declared_scope, "pin": row.rule_blob,
                    "scope": row.input_scope, "files": isinstance(row.reads, ReadFiles),
                    "fingerprint": row.input_fingerprint, "facts": {}}

        branch = self._style_branch()
        history = [evidence(row) for row in rows]
        request = {"rows": history, "filtered": False, "rule": rule.rule_id, "pin": rule.blob,
                   "identity": rule.judgment_identity, "path": path, "directories": tip.crate_dirs,
                   "blob": tip.blobs.get(path), "tier": rule.tier, "scope": rule.input_scope}
        while True:
            action, index, value = json_list(_decision(writer, "rule-state", request))
            if action == "survivors":
                rows = self._rows_after_removals(rows, tip.commit, at_tip)
                history = [evidence(row) for row in rows]
                request.update(rows=history, filtered=True)
                continue
            if action == "done":
                return cast(CellState, index), text(value)
            position = number(index)
            row = rows[position]
            scope = CellInputScope(text(value))
            result: bool | None = None
            if action == "pin":
                result = self._judgment_rule_matches(row.rule_blob, rule)
            elif action == "inputs":
                if reads is not None:
                    if isinstance(row.reads, ReadFiles):
                        reads.file_sets.add(row.reads.paths)
                    else:
                        reads.scopes.add(self._scope_plan(writer, row, scope)[0])
                result = self._judgment_inputs_match(row, tip, scope, path, rule.family, synced=reads is not None)
            else:
                try:
                    if action in ("ancestor", "file_ancestor"):
                        result = at_tip(row.commit)
                        if action == "file_ancestor" and result and reads is not None:
                            reads.scopes.add(CellInputScope.FILE)
                    else:
                        if reads is not None:
                            reads.branch = True
                        if isinstance(branch, StoredStyleBranch):
                            commit = self._branch_commit(branch.name)
                            if action == "absent":
                                result = path not in self._tip(commit).entries
                            elif action == "branch_inputs":
                                result = self._judgment_inputs_match(row, self._tip(commit), scope, path, rule.family)
                            else:
                                if action == "branch":
                                    _ = self._tip(commit)
                                result = self._is_ancestor(row.commit, commit)
                except GitReadFailed:
                    if not self._judged_commit_missing(row.commit):
                        raise
                except LedgerError:
                    pass
            key = "ancestor" if action == "file_ancestor" else text(action)
            json_object(history[position]["facts"])[key] = result

    def _judgment_state(self, rule: Rule, path: str, tip: RepositoryTip,
                        reads: CellTipReads | None = None) -> tuple[CellState, str]:
        """The cell's state at tip, with the verdict that gives it.

        A removed row in tip ends the cell: a file at the path now is a new cell, so no row at a commit before the removal
        judges it (_rows_after_removals). A removed row only in the style branch, whose file is gone there, gives awaiting
        merge.
        """
        def at_tip(commit: str) -> bool:
            if reads is None:
                return self._is_ancestor(commit, tip.commit)
            reads.commits.add(commit)
            self._judgment_reads.add(commit)
            return reads.ancestor(commit)

        judgments = self._judgments(rule.rule_id, path)
        if self._ticket_writer is not None:
            return self._state_in_rust(self._ticket_writer, rule, path, tip, reads, at_tip, judgments)
        rows = self._rows_after_removals(judgments, tip.commit, at_tip)
        scope = _cell_scope(rule, path, tip)
        pending = ""
        # Inactive generations remain history, but never supply coverage.
        judged = not rows and self._connection.execute(
            "SELECT 1 FROM judgments j WHERE j.rule=? AND j.path=? AND j.verdict!='removed' "
            + "AND NOT EXISTS (SELECT 1 FROM active_judgments active WHERE active.id=j.id) LIMIT 1", (rule.rule_id, path),
        ).fetchone() is not None
        declared = next((row.declared_scope for row in rows if row.verdict != "removed"), DeclaredInputScope.RULE)
        style_branch = self._style_branch()
        for row in rows:
            if row.verdict == "removed":
                try:
                    if not pending and reads is not None:
                        reads.branch = True
                    if not pending and isinstance(style_branch, StoredStyleBranch):
                        branch_commit = self._branch_commit(style_branch.name)
                        if self._is_ancestor(row.commit, branch_commit) and path not in self._tip(branch_commit).entries:
                            pending = row.verdict
                except GitReadFailed:
                    if self._judged_commit_missing(row.commit):
                        continue
                    raise
                except LedgerError:
                    pass
                continue
            judged = True
            if row.declared_scope != declared or not self._judgment_rule_matches(row.rule_blob, rule):
                continue
            try:
                ancestor = at_tip(row.commit)
            except GitReadFailed:
                if self._judged_commit_missing(row.commit):
                    continue
                raise
            except LedgerError:
                continue
            if ancestor:
                if reads is not None:
                    if isinstance(row.reads, ReadFiles):
                        reads.file_sets.add(row.reads.paths)
                    else:
                        reads.scopes.add(_comparison_scope(row.declared_scope, scope))
                if self._judgment_inputs_match(row, tip, scope, path, rule.family, synced=reads is not None):
                    return "current", row.verdict
            if not ancestor and reads is not None:
                reads.branch = True
            if not ancestor and isinstance(style_branch, StoredStyleBranch):
                try:
                    branch_commit = self._branch_commit(style_branch.name)
                    checked_tip = self._tip(branch_commit)
                    if self._is_ancestor(row.commit, branch_commit) and self._judgment_inputs_match(row, checked_tip, scope, path, rule.family):
                        if not pending:
                            pending = row.verdict
                except GitReadFailed:
                    if self._judged_commit_missing(row.commit):
                        continue
                    raise
                except LedgerError:
                    continue
        if pending:
            return "awaiting merge", pending
        return ("stale" if judged else "open"), ""

    def _cell_dependencies(self, rule: Rule, path: str, reads: CellTipReads) -> CellDependencies:
        rows = cast(list[tuple[int]], self._connection.execute(
            "SELECT id FROM judgments WHERE rule=? AND path=?", (rule.rule_id, path)).fetchall())
        return CellDependencies((
            *(("judgments", str(id), "") for (id,) in rows),
            *(("git_object", object_id, object_id) for object_id in sorted(self._judgment_reads)),
        ), reads.encode())

    def _cell_scope_identity(self, tip: RepositoryTip, scope: CellInputScope, path: str, *, modules: bool) -> str:
        if scope in (CellInputScope.MODULE, CellInputScope.FILE) and path not in tip.blobs:
            return ""
        commit, _, member = _input_key(tip, scope, path)
        if scope == CellInputScope.MODULE:
            member = PurePosixPath(path).parent.as_posix()
        key = (commit, scope, member, modules)
        if key not in self._cell_scope_identities:
            fingerprint = self._fingerprint(tip, scope, path)
            entries = self._scope_inputs(tip, scope, path) if modules else {}
            self._cell_scope_identities[key] = input_identity((
                fingerprint, sorted((name, entry.mode, entry.kind, entry.object) for name, entry in entries.items())))
        return self._cell_scope_identities[key]

    @staticmethod
    def _cell_inputs(cells: JudgmentCells, rule: Rule, path: str, tip: RepositoryTip, crate: str) -> tuple[object, ...]:
        return (cells.facts.object_store, rule.rule_id, rule.blob, rule.judgment_identity,
                rule.tier, rule.family, _cell_scope(rule, path, tip), path, crate, tip.blobs.get(path))

    def _maintained_judgment(self, cells: JudgmentCells, rule: Rule, path: str,
                             tip: RepositoryTip, crate: str, branch: str) -> tuple[CellState, str]:
        self._judgment_reads = set()
        def ancestor(commit: str) -> bool:
            return self._synced_cell_ancestor(cells.facts, commit, tip.commit)

        reads = CellTipReads(ancestor)
        base = self._cell_inputs(cells, rule, path, tip, crate)

        def identity(encoded: str) -> str | None:
            if not encoded:
                return cell_identity(base)
            commits, scopes, file_sets, uses_branch = cast(
                tuple[list[str], list[str], list[list[str]], bool], json.loads(encoded))
            try:
                ancestry = tuple(ancestor(commit) for commit in commits)
                scoped = tuple(self._cell_scope_identity(tip, CellInputScope(item), path, modules=rule.family == "modules")
                               for item in scopes)
            except GitReadFailed:
                # Let the judgment handle Git errors in the order in which it reads its inputs.
                return None
            files = tuple(tuple((name, tip.blobs.get(name), tip.entries[name].mode if name in tip.blobs else "")
                                for name in sorted({path, *names})) for names in file_sets)
            return cell_identity((base, encoded, ancestry, scoped, files, branch if uses_branch else ""))

        def calculate() -> tuple[CellState, str]:
            with self._maintained_cell_reads():
                return self._judgment_state(rule, path, tip, reads)
        return cells.result(rule.rule_id, path, identity, self._judgment_objects_available,
                            calculate,
                            lambda: self._cell_dependencies(rule, path, reads),
                            crate=crate, family=rule.family, tier=rule.tier)

    @contextmanager
    def _maintained_cell_reads(self) -> Generator[None]:
        """Read and keep the immutable comparison, ancestry and code facts that a judgment reads."""
        previous = self._maintaining_cell
        self._maintaining_cell = True
        try:
            yield
        finally:
            self._maintaining_cell = previous

    def _style_branch(self) -> StyleBranch:
        branches = cast(list[tuple[str]], self._connection.execute("SELECT style_branch FROM sync WHERE id=1").fetchall())
        return StoredStyleBranch(branches[0][0]) if branches and branches[0][0] else NoStoredStyleBranch()

    def _branch_commit(self, branch: str) -> str:
        if branch not in self._branch_tips:
            self._branch_tips[branch] = _git(self.repo, "rev-parse", "--verify", f"{branch}^{{commit}}")
        return self._branch_tips[branch]

    def _repeated_judgments(self, cells: Iterable[Cell], base: str) -> Iterator[tuple[Cell, Judgment, CellInputScope]]:
        """Yield each stale cell that a ticket based at base cannot change, with its newest judgment and input scope.

        The newest judgment (current rule blob, newest declared scope) is in base and in the style branch, and its
        inputs at base are the inputs that judgment saw: a new judgment at base repeats it. The scope is taken at the
        synced tip, as the stale verdict takes it.
        """
        tip = self._tip(base)
        try:
            synced = self._synced_tip()
            match self._style_branch():
                case StoredStyleBranch(name):
                    merged = self._branch_commit(name)
                case NoStoredStyleBranch():
                    merged = synced.commit
        except GitReadFailed:
            raise
        except LedgerError:
            return
        for cell in cells:
            if cell.state != "stale":
                continue
            rule = _judgment_rule(self._component_rule(cell.rule), cell.path)
            scope = _cell_scope(rule, cell.path, synced)
            # Rows before a removal in base judged a file that is gone.
            rows = self._rows_after_removals(self._judgments(cell.rule, cell.path), tip.commit)
            for row in rows:
                if row.verdict == "removed":
                    break
                if row.declared_scope != rows[0].declared_scope or not rule_catalog.judged_text_unchanged(row.rule_blob, rule):
                    continue
                try:
                    # The comparisons are immutable facts, so a later refill reads them from the ledger.
                    with self._maintained_cell_reads():
                        repeats = (self._is_ancestor(row.commit, tip.commit) and self._is_ancestor(row.commit, merged)
                                   and self._judgment_inputs_match(row, tip, scope, cell.path, rule.family))
                except GitReadFailed:
                    raise
                except LedgerError:
                    repeats = False
                if repeats:
                    yield cell, row, scope
                break

    def _ticket_coverage(self, **selection: object) -> dict[str, object]:
        checkout = self._rule_checkouts[-1] if self._rule_checkouts else self.repo

        def attempt() -> dict[str, object]:
            revision = self.selection_revision()
            workspace = None
            global_root = str(style_rules.NATE_STYLE_DIR.resolve())
            if "coverage" in selection and self._ticket_writer is not None and revision is not None:
                tip = self._tip(self.synced_commit(), facts=TipFacts.ON_DEMAND)
                coverage = style_reader.json_object(selection["coverage"])
                roots = [global_root, str(checkout)] if coverage["rule"] is None and coverage["member"] is None else None
                workspace = cast(dict[str, object] | None, _decision(
                    self._ticket_writer, "coverage", {"workspace": [tip.tree, roots]}))
            try:
                if workspace is not None and "report" in workspace:
                    reply = style_reader.json_object(workspace["report"])
                else:
                    reply = _rule_request.read("ticket_coverage", repo=str(self.repo), ledger=str(self.database),
                                               checkout=str(checkout), global_root=global_root,
                                               selection=selection, workspace=workspace)
            except (OSError, ValueError, style_reader.ReaderError) as error:
                raise CheckCouldNotRun(str(error)) from error
            if "git_failure" in reply:
                action, status, detail = cast(tuple[str, int, str], reply["git_failure"])
                raise GitReadFailed(("git", "-C", str(self.repo), action), status, detail)
            if "lint" in selection:
                return reply  # The configuration and the rule pins come from Git and the rule files, not from the ledger.
            expected = "absent" if revision is None else {"revision": revision}
            if ((selection.keys().isdisjoint(("holdings", "lint_states", "checkpoint", "decline", "history"))
                 and "ledger_revision" not in reply)
                    or reply.get("ledger_revision", expected) != expected
                    or self.selection_revision() != revision):
                raise ChangedBeforeLock("the ledger changed during coverage")
            return reply

        reply = self._retry(attempt)
        if "lint" in selection:
            self._loaded_catalog = UnloadedRuleCatalog()
        else:
            self._catalog = rule_catalog.load_rules(checkout, catalog=reply)
        return style_reader.json_object(reply["result"])

    def judged_at_base(self, cells: Iterable[Cell], base: str) -> tuple[Cell, ...]:
        """Return the stale cells that a ticket based at base cannot change. Only a merge into base changes their inputs."""
        if self._ticket_writer is not None and self._connection.in_transaction:
            stale = tuple(cell for cell in cells if cell.state == "stale")
            if not stale:
                return ()
            tip = self._tip(base)
            keys = [(cell.rule, cell.path) for cell in stale]
            history = cast(dict[str, object], _decision(self._ticket_writer, "coverage", {"history": keys}))
            # A savepoint rollback can restore an earlier revision. Compare the selected rows too.
            inputs = (tip.commit, history, tuple(self._rule_checkouts), self.selection_revision())
            if (self._publishing_selection and not history["branch"]
                    and self._base_read == (*inputs, self._connection.total_changes, self._loaded_catalog)):
                return tuple(stale[i] for i in self._base_indices)
            result = self._ticket_coverage(history={"history": history, "query": {"repeated": tip.commit}})
            ancestry = cast(list[tuple[tuple[str, str], bool]], result["ancestry"])
            if ancestry:
                facts = self._judgment_facts()
                with facts.publication():
                    for pair, answer in ancestry:
                        facts.store_input("ancestor", pair, JUDGMENT_READER_VERSION, json.dumps(answer))
            indices = tuple(cast(list[int], result["repeated"]))
            if self._publishing_selection and not history["branch"]:
                self._base_read = (*inputs, self._connection.total_changes, self._loaded_catalog)
                self._base_indices = indices
            return tuple(stale[i] for i in indices)
        if self._ticket_source is style_config.ReaderSource.RUST and not self._connection.in_transaction:
            supplied = tuple(cells)
            tip = self._tip(base)
            result = self._ticket_coverage(repeated={"cells": [asdict(cell) for cell in supplied], "base": tip.commit})
            return tuple(supplied[i] for i in cast(list[int], result["repeated"]))
        return tuple(cell for cell, _, _ in self._repeated_judgments(cells, base))

    def _lint_coverage(self, tool: LintTool, tip: RepositoryTip) -> LintCoverage:
        config_hash = _config_hash(self.repo, tip, tool)
        if self._ticket_writer is not None:
            run = cast(tuple[bool, bool, dict[str, int], dict[str, str], int | None],
                       _decision(self._ticket_writer, "coverage", {"lint": (tool, tip.tree, config_hash)}))
            return LintCoverage(*run)
        rows = cast(list[tuple[int, str, str, int, str, str]], self._connection.execute(
            "SELECT id,tree,config_hash,passed,diagnostics_json,rule_blobs_json FROM lint_runs "
            + "WHERE tool=? AND scope='workspace' AND tree=? AND config_hash=? ORDER BY id DESC",
            (tool, tip.tree, config_hash),
        ).fetchall())
        for run, tree, config, passed, serialized, rule_blobs_json in rows:
            if tree == tip.tree and config == config_hash:
                diagnostics = cast(dict[str, int], json.loads(serialized))
                rule_blobs = cast(dict[str, str], json.loads(rule_blobs_json))
                return LintCoverage(True, bool(passed), diagnostics, rule_blobs, run)
        has_runs = self._connection.execute(
            "SELECT 1 FROM lint_runs WHERE tool=? AND scope='workspace' LIMIT 1", (tool,)).fetchone() is not None
        return LintCoverage(has_runs, False, {}, {})

    def _coverage(self, rule_id: str | None = None, crate: str | None = None) -> Iterator[tuple[Cell, str]]:
        with self._refill_publication():
            yield from self._coverage_rows(rule_id, crate)
            # A coverage read inside a selection commits its cells now; the declaration stage does not hold them.
            self._flush_refill_writes()

    def _locked_judgments(self, writer: style_reader.TicketWriter, cells: JudgmentCells, tip: RepositoryTip,
                          members: list[tuple[Rule, str, str, str]]) -> dict[tuple[str, str], tuple[Cell, str]]:
        if not members:
            return {}
        keys = [(component.rule_id, path) for component, path, _, _ in members]
        history = cast(dict[str, object], _decision(writer, "coverage", {"history": keys}))
        result = self._ticket_coverage(history={"history": history, "query": "states"})
        states = cast(list[tuple[CellState, str | None]], result["states"])
        rows = cast(list[dict[str, object]], history["cells"])
        publications: list[dict[str, object]] = []
        answers: dict[tuple[str, str], tuple[Cell, str]] = {}
        for (component, path, owner, scope), (state, verdict), row in zip(members, states, rows, strict=True):
            cell = Cell(component.rule_id, path, owner, cast(Tier, component.tier), component.family, state)
            answers[cell.rule, path] = cell, verdict or ""
            publications.append({"cell": asdict(cell), "ids": row["ids"], "verdict": verdict or "",
                                 "scope": scope, "blob": tip.blobs.get(path), "pin": component.blob,
                                 "judgment": component.judgment_identity})
        facts = cells.facts
        request = facts.rust
        if request:
            def save() -> None:
                _ = request("save-history", facts.object_store, history["tip"], result["ancestors"],
                            facts.catalog, JUDGMENT_READER_VERSION, publications)
            facts.publish(save)
        return answers

    def _locked_members(self, writer: style_reader.TicketWriter, tip: RepositoryTip, rule: str | None,
                        crate: str | None) -> list[tuple[Rule, bool, list[tuple[str, str, str]]]]:
        catalog = self._catalog
        rules = [{"id": item.rule_id, "tier": item.tier, "scope": item.input_scope,
                  "surface": item.candidates.surface if item.candidates else "",
                  "reach": item.reach.crate_dir.as_posix() if isinstance(item.reach, MemberReach) else "."}
                 for item in catalog]
        groups = cast(list[tuple[int, str, Tier, bool, list[tuple[str, str, str]]]],
                      _decision(writer, "coverage", {"members": {
                          "requested": rule, "tip": tip.commit, "member": crate, "rust": tip.rust_files,
                          "crates": tip.crate_dirs, "rules": rules}}))
        return [(replace(catalog[index], rule_id=name, tier=tier), lint, paths)
                for index, name, tier, lint, paths in groups]

    def _locked_coverage(self, writer: style_reader.TicketWriter, cells: JudgmentCells, tip: RepositoryTip,
                         rule: str | None, crate: str | None) -> Iterator[tuple[Cell, str]]:
        groups = self._locked_members(writer, tip, rule, crate)
        judgments = [(item, path, owner, scope) for item, lint, paths in groups if not lint
                     for path, owner, scope in paths]
        answers = self._locked_judgments(writer, cells, tip, judgments)
        lint_groups = [(item, paths) for item, lint, paths in groups if lint]
        if lint_groups:
            mechanisms = [style_rules.parse_frontmatter(item.path)["mechanism"] for item, _ in lint_groups]
            tools = cast(list[LintTool], _decision(writer, "coverage", {"tools": mechanisms}))
            runs: dict[LintTool, LintCoverage] = {tool: self._lint_coverage(tool, tip) for tool in dict.fromkeys(tools)}
            paths_by_tool: dict[LintTool, dict[str, list[str]]] = {tool: {} for tool in runs}
            for (item, paths), tool in zip(lint_groups, tools, strict=True):
                paths_by_tool[tool][item.rule_id] = [path for path, _, _ in paths]
            reply = self._ticket_coverage(lint_states={"runs": [
                {"paths": paths_by_tool[tool], "has_runs": run.has_runs, "passed": run.passed,
                 "diagnostics": run.diagnostics, "pins": run.rule_blobs}
                for tool, run in runs.items()]})
            states = cast(dict[str, list[CellState]], reply["lint_states"])
            publications: list[dict[str, object]] = []
            for (item, paths), tool in zip(lint_groups, tools, strict=True):
                run = runs[tool]
                for (path, owner, _), state in zip(paths, states[item.rule_id], strict=True):
                    cell = Cell(item.rule_id, path, owner, cast(Tier, item.tier), item.family, state)
                    answers[item.rule_id, path] = cell, ""
                    publications.append({"cell": asdict(cell), "tool": tool, "run": run.run, "pin": item.blob,
                                         "judgment": item.judgment_identity, "blob": tip.blobs.get(path)})
            facts = cells.facts
            request = facts.rust
            if self._maintain_judgments and request and publications:
                misses = request("lookup-lint", facts.catalog, facts.object_store, JUDGMENT_READER_VERSION, publications)
                if misses:
                    versions = facts.source_versions()
                    def save() -> None:
                        _ = request("save-lint", versions, misses)
                    facts.publish(save)
        cells.used.update(answers)
        for item, _, paths in groups:
            for path, _, _ in paths:
                yield answers[item.rule_id, path]
        if self._maintain_judgments:
            cells.finish((item.rule_id for item, _, _ in groups), crate, all_rules=rule is None)

    def _coverage_rows(self, rule_id: str | None = None, crate: str | None = None) -> Iterator[tuple[Cell, str]]:
        self._catalog = self._load_rules()
        self._branch_tips.clear()
        self._synced_cell_ancestors.clear()
        self._cell_scope_identities.clear()
        tip = self._synced_tip()
        self._refresh_sites(tip)
        self._judgment_objects.clear()
        roots = tuple(sorted({str(rule.path.parent) for rule in self._catalog}))
        rule_stores: list[tuple[str, int, int]] = []
        for root in roots:
            repository = next((parent for parent in Path(root).parents if (parent / ".git").exists()), None)
            if repository is not None:
                identity = rule_catalog.RuleRepositoryIdentity.at(repository)
                rule_stores.append((str(identity.common_dir), *identity.object_store_identity))
        facts = self._judgment_facts()
        facts.catalog = input_identity((str(self.repo), tuple(map(str, self._rule_checkouts)), roots, rule_stores))
        maintained = JudgmentCells(facts, "synced", crate)
        if self._maintain_judgments:
            facts.observe_sources()
            objects = cast(list[tuple[str]], self._connection.execute(SYNCED_CELL_OBJECTS, (facts.catalog,)).fetchall())
            _ = self._judgment_objects_available(tuple(name for (name,) in objects))
        if self._ticket_writer is not None:
            with _rule_request.session(_requirements(self._ticket_writer)):
                yield from self._locked_coverage(self._ticket_writer, maintained, tip, rule_id, crate)
            return
        style_branch = self._style_branch()
        branch = ""
        if isinstance(style_branch, StoredStyleBranch):
            try:
                branch = self._branch_commit(style_branch.name)
            except (LedgerError, GitReadFailed) as error:
                branch = str(error)
        observed_rules: list[str] = []
        lint_tools: dict[LintTool, LintCoverage] = {}
        if rule_id is not None:
            if rule_id.endswith("#uncovered"):
                _ = self._component_rule(rule_id)
            elif not any(rule.rule_id == rule_id for rule in self._catalog):
                raise LedgerError(f"unknown rule {rule_id}")
        for definition in self._catalog:
            if rule_id is not None and definition.rule_id != base_rule(rule_id):
                continue
            if definition.tier in ("E", "unclassified"):
                continue
            files = [path for path in tip.rust_files if not isinstance(definition.reach, MemberReach)
                     or _under(path, definition.reach.crate_dir.as_posix())]
            sites = self._listed_sites(definition.rule_id, tip) if definition.tier in ("B", "D") else ()
            if definition.tier == "B":
                paths = sorted({site.path for site in sites})
            elif definition.tier == "D":
                paths = (sorted({tip.crate(path) for path in files} | {site.crate for site in sites})
                         if definition.input_scope == "manifest" else sorted(set(files) | {site.path for site in sites}))
            else:
                paths = files
            components = [(definition, paths)]
            if definition.tier == "B" and definition.candidates is not None and definition.candidates.surface == "partial":
                components.append((replace(definition, rule_id=definition.rule_id + "#uncovered", tier="C"), files))
            lint_coverage = LintCoverage(False, False, {}, {})
            lint_key = ""
            if definition.tier == "A":
                tool = cast(LintTool, style_rules.parse_frontmatter(definition.path)["mechanism"][0])
                lint_key = tool
                if tool not in lint_tools:
                    lint_tools[tool] = self._lint_coverage(tool, tip)
                lint_coverage = lint_tools[tool]
            for component, component_paths in components:
                if rule_id is not None and rule_id.endswith("#uncovered") and component.rule_id != rule_id:
                    continue
                observed_rules.append(component.rule_id)
                for path in component_paths:
                    cell_crate = path if component.tier == "D" and component.input_scope == "manifest" else tip.crate(path)
                    if crate is not None and cell_crate != crate:
                        continue
                    if component.tier == "A":
                        state: CellState = "open"
                        if lint_coverage.has_runs:
                            state = "current" if (lint_coverage.passed and lint_coverage.diagnostics.get(path, 0) == 0
                                                  and rule_catalog.judged_text_unchanged(lint_coverage.rule_blobs.get(component.rule_id, ""), component)) else "stale"
                        verdict = ""
                        if self._maintain_judgments:
                            lint_identity = cell_identity((lint_key, lint_coverage.run, state, component.blob,
                                                           component.judgment_identity, facts.object_store,
                                                           tip.blobs.get(path), cell_crate, component.family))
                            state, verdict = maintained.result(
                                component.rule_id, path, lambda _: lint_identity, self._judgment_objects_available,
                                lambda: (state, verdict),
                                lambda: CellDependencies((("lint_tool", lint_key, ""),)),
                                crate=cell_crate, family=component.family, tier=component.tier)
                    else:
                        judged_rule = _judgment_rule(component, path)
                        state, verdict = (self._maintained_judgment(maintained, judged_rule, path, tip, cell_crate, branch)
                                          if self._maintain_judgments else self._judgment_state(judged_rule, path, tip))
                    yield Cell(component.rule_id, path, cell_crate, cast(Tier, component.tier), component.family, state), verdict
        if self._maintain_judgments:
            maintained.finish(observed_rules, crate, all_rules=rule_id is None)

    def _coverage_report(self, rule: str | None, crate: str | None, *, cells: bool) -> dict[str, object]:
        _ = self.synced_commit()
        report = self._ticket_coverage(coverage={"rule": rule, "member": crate, "cells": cells})
        self._refresh_sites(self._synced_tip())
        if self._maintain_judgments:
            self._judgment_facts().observe_sources()
            self._flush_refill_writes()
        return report

    def _reports_coverage(self, rule_id: str | None) -> bool:
        """The Rust report reads outside a transaction. It refuses the name of an unclassified rule."""
        return (self._ticket_source is style_config.ReaderSource.RUST and not self._connection.in_transaction
                and (rule_id is None or not any(rule.rule_id == rule_id and rule.tier == "unclassified"
                                                for rule in self._load_rules())))

    def cells(self, rule: str | None = None, crate: str | None = None) -> Iterator[Cell]:
        if self._reports_coverage(rule):
            report = self._coverage_report(rule, crate, cells=True)
            for data in cast(list[dict[str, object]], report["cells"]):
                yield Cell(style_reader.json_text(data["rule"]), style_reader.json_text(data["path"]),
                            style_reader.json_text(data["crate"]), cast(Tier, data["tier"]),
                            cast(Family | None, data["family"]), cast(CellState, data["state"]))
            return
        for cell, _ in self._coverage(rule, crate):
            yield cell

    def rule_counts(self, scope: CoverageScope) -> tuple[RuleCounts, ...]:
        return self._rule_counts(scope, None)

    def _rule_counts(self, scope: CoverageScope, rule_id: str | None) -> tuple[RuleCounts, ...]:
        crate = _crate_filter(scope)
        # The report counts the whole rule when a caller names one part of it.
        whole_rule = rule_id is None or not rule_id.endswith(UNCOVERED_SUFFIX)
        if whole_rule and self._reports_coverage(rule_id):
            report = self._coverage_report(rule_id, crate, cells=False)
            return tuple(RuleCounts(style_reader.json_text(row["rule_id"]), cast(Tier, row["tier"]),
                                    style_reader.json_integer(row["current"]), style_reader.json_integer(row["stale"]),
                                    style_reader.json_integer(row["open"]), style_reader.json_integer(row["awaiting_merge"]),
                                    style_reader.json_integer(row["held"]), cast(InputScope, row["input_scope"]),
                                    cast(bool, row["complete"]))
                         for row in cast(list[dict[str, object]], report["rules"]))
        return self._count_rows(self._coverage(rule_id, crate))

    def _count_rows(self, coverage: Iterable[tuple[Cell, str]]) -> tuple[RuleCounts, ...]:
        if self._ticket_writer is not None:
            records = [(cell.rule, cell.state, verdict) for cell, verdict in coverage]
            rules = [(rule.rule_id, rule.tier, rule.input_scope) for rule in self._catalog]
            result = _decision(self._ticket_writer, "coverage", {"counts": (rules, records)})
            return tuple(RuleCounts(*row) for row in cast(
                list[tuple[str, Tier, int, int, int, int, int, InputScope, bool]], result))
        states: dict[str, Counter[CellState]] = {}
        held: Counter[str] = Counter()
        for cell, verdict in coverage:
            rule_id = base_rule(cell.rule)
            if rule_id not in states:
                states[rule_id] = Counter()
            states[rule_id][cell.state] += 1
            if cell.state == "current" and verdict == "held":
                held[rule_id] += 1
        rows: list[RuleCounts] = []
        for definition in self._catalog:
            if definition.tier == "unclassified":
                continue
            counts = states.get(definition.rule_id, Counter())
            rows.append(RuleCounts(definition.rule_id, definition.tier,
                                   counts["current"], counts["stale"], counts["open"], counts["awaiting merge"],
                                   held[definition.rule_id], definition.input_scope))
        return tuple(rows)

    def status(self, rule: str | None = None, scope: CoverageScope = _WHOLE_REPOSITORY, as_json: bool = False) -> None:
        if as_json:
            coverage = tuple(self.cells(rule, _crate_filter(scope)))
            unclassified = self._unclassified_rules()
            print(json.dumps({"cells": [asdict(cell) for cell in coverage], "unclassified_rules": unclassified}, sort_keys=True))
        else:
            rows = self._rule_counts(scope, rule)
            # A component needs the parent rule's completion state in the same scope.
            repository_rows = self.rule_counts(scope) if rule else rows
            complete = {row.rule_id: row.complete for row in repository_rows}
            unclassified = self._unclassified_rules()
            if unclassified:
                print(f"unclassified: {len(unclassified)} rules — pull nate_style")
            print("rule\tcurrent\tstale\topen\tawaiting merge\theld\tdone")
            for row in rows:
                if rule and row.rule_id != base_rule(rule):
                    continue
                counts = [str(count) for count in (row.current, row.stale, row.open, row.awaiting_merge, row.held)]
                print("\t".join([row.rule_id, *counts, str(complete[row.rule_id]).lower()]))


@dataclass(frozen=True)
class LedgerLocation:
    repo: Path
    database: Path
    common_directory: Path | UnresolvedGitCommonDirectory = field(default=_UNRESOLVED_GIT_COMMON_DIRECTORY, compare=False)


# The tables that save a run or phase folder while a ticket waits for a later step, each with its query.
_SAVED_RUN_PATHS = (
    (frozenset({"tickets"}), "SELECT id,reservation_session_dir FROM tickets WHERE reservation_session_dir!=''"),
    (frozenset({"ticket_publications"}), "SELECT ticket,session_dir FROM ticket_publications WHERE session_dir!=''"),
    (frozenset({"pending_ticket_drops"}),
     "SELECT ticket,run FROM pending_ticket_drops UNION SELECT ticket,phase_run FROM pending_ticket_drops"),
    (frozenset({"ticket_berth_claims", "ticket_berth_claim_work"}),
     "SELECT c.ticket,w.directory FROM ticket_berth_claims c JOIN ticket_berth_claim_work w USING(reservation) WHERE c.released=0"),
)


def _state_directory() -> Path:
    return Path(os.environ.get("STYLE_LEDGER_STATE_DIR", str(Path.home() / ".local/state/style"))).expanduser()


def ledger_location(repo: Path) -> LedgerLocation:
    repo = repo.expanduser().resolve()
    root, common_directory = _git(repo, "rev-parse", "--path-format=absolute",
                                 "--show-toplevel", "--git-common-dir").splitlines()
    repo, common = Path(root), Path(common_directory)
    main_repo = common.parent
    return LedgerLocation(repo, _state_directory() / main_repo.name / "ledger.sqlite", common)


def tickets_naming_run(run: Path) -> list[str]:
    """List the tickets of every ledger that save a path in this run folder for a later step."""
    inside = f"{run}/"
    tickets: set[str] = set()
    for database in sorted(_state_directory().glob("*/ledger.sqlite")):
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=BUSY_TIMEOUT_SECONDS)) as connection:
            if style_config.ticket_source() is style_config.ReaderSource.RUST:
                writer = style_reader.TicketWriter(connection)
                tickets.update(cast(list[str], _decision(writer, "shared", {"run_references": str(run)})))
                continue
            tables = {name for (name,) in cast(list[tuple[str]], connection.execute(
                "SELECT name FROM sqlite_schema WHERE type='table'").fetchall())}
            for needed, query in _SAVED_RUN_PATHS:
                if needed <= tables:
                    rows = cast(list[tuple[str, str]], connection.execute(query).fetchall())
                    tickets.update(ticket for ticket, path in rows if f"{path}/".startswith(inside))
    return sorted(tickets)


def open_ledger(repo: Path, *, access: LedgerAccess = LedgerAccess.READ_WRITE,
                resolver: session_staff.RowResolver | None = None) -> Ledger:
    location = ledger_location(repo)
    return Ledger(location.repo, location.database, access=access, resolver=resolver,
                  common_directory=location.common_directory)


def record_phase_berth_claim(root: Path, owner: staff.StaffId, ticket_id: str, reservation: str,
                            phase_directory: Path) -> None:
    """Record a phase's exact claim under its ticket owner's identity."""
    with open_ledger(root) as ledger:
        ledger.record_berth_claim(ticket_id, reservation, root, phase_directory=phase_directory, owner=owner)


def record_refill(repo: Path, unit: str, outcome: str) -> None:
    """Save a refill result without loading rules or changing the schema."""
    database = ledger_location(repo).database
    if not database.is_file():
        return
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True,
                                timeout=BUSY_TIMEOUT_SECONDS)) as connection, connection:
        now = _now()
        writer = _split_writer(connection)
        if writer is not None:
            _ = connection.execute("BEGIN IMMEDIATE")
            if writer.write("save-result", (unit, now, outcome)) != {"result": None}:
                raise LedgerError("cargo style did not save the refill result")
            return
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='refill_results'").fetchone():
            return
        _ = connection.execute(
            "INSERT INTO refill_results(unit,at,outcome) VALUES (?,?,?) "
            + "ON CONFLICT(unit) DO UPDATE SET at=excluded.at,outcome=excluded.outcome",
            (unit, now, outcome),
        )


@dataclass(frozen=True)
class RecordedSplit:
    ready: int
    changed: int
    structure: int
    other: int
    measured_at: str


@dataclass(frozen=True)
class NoSplitRecorded:
    """The unit has no completed split scan."""


def require_split_table(database: Path) -> None:
    """Refuse an old stored schema before a split scans its backup."""
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True,
                                timeout=BUSY_TIMEOUT_SECONDS)) as connection:
        if style_config.ticket_source() is style_config.ReaderSource.RUST:
            _ = _decision(style_reader.TicketWriter(connection), "shared", "require_split_table")
            return
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='refill_results'").fetchone():
            raise LedgerError("ledger has no refill_results (schema below 25)")


class SplitTimedOut(TimeoutError):
    """The split has used all of its time."""


@dataclass(frozen=True)
class SplitDeadline:
    at: float
    timeout_minutes: float
    clock: Callable[[], float] = time.monotonic

    def timeout_error(self) -> SplitTimedOut:
        return SplitTimedOut(f"time limit of {self.timeout_minutes:g} min reached")

    def remaining_seconds(self) -> float:
        remaining = self.at - self.clock()
        if remaining <= 0:
            raise self.timeout_error()
        return remaining


def record_split(repo: Path, unit: str, split: RecordedSplit) -> None:
    """Save a complete split for a repository."""
    database = ledger_location(repo).database.resolve()
    with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True,
                                timeout=BUSY_TIMEOUT_SECONDS)) as connection, connection:
        _upsert_split(connection, unit, split, _split_writer(connection))


def record_split_at(database: Path, unit: str, split: RecordedSplit, *, deadline: SplitDeadline) -> None:
    """Use the deadline until commit starts, then report the commit result."""
    _ = deadline.remaining_seconds()
    with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=0)) as connection:
        writer = _split_writer(connection)
        remaining = deadline.remaining_seconds()
        busy_ms = int(1000 * min(BUSY_TIMEOUT_SECONDS, remaining))
        _ = connection.execute(f"PRAGMA busy_timeout = {busy_ms}")
        # The ledger uses rollback journaling. An exclusive lock covers both the write and commit.
        try:
            _ = connection.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            # SQLite rounds the busy timeout to milliseconds.
            if remaining <= BUSY_TIMEOUT_SECONDS and error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                raise deadline.timeout_error() from error
            raise
        _ = deadline.remaining_seconds()
        _ = connection.execute("PRAGMA busy_timeout = 0")
        _upsert_split(connection, unit, split, writer)
        _ = deadline.remaining_seconds()
        connection.commit()


def _split_writer(connection: sqlite3.Connection) -> style_reader.TicketWriter | None:
    # Check the installation before the exclusive lock and its timeout calculation.
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        return style_reader.TicketWriter(connection)
    return None


def _upsert_split(connection: sqlite3.Connection, unit: str, split: RecordedSplit,
                  writer: style_reader.TicketWriter | None) -> None:
    if writer is not None:
        if not connection.in_transaction:
            _ = connection.execute("BEGIN IMMEDIATE")
        if writer.write("split", {
            "unit": unit, "measured_at": split.measured_at, "ready": split.ready,
            "changed": split.changed, "structure": split.structure, "other": split.other,
        }) != {"status": "applied"}:
            raise LedgerError("cargo style ticket split did not apply the checked change")
        return
    _ = connection.execute(
        "INSERT INTO refill_results(unit,at,outcome,split_at,ready,changed,structure,other) "
        + "VALUES (?,'','',?,?,?,?,?) ON CONFLICT(unit) DO UPDATE SET "
        + "split_at=excluded.split_at,ready=excluded.ready,changed=excluded.changed,"
        + "structure=excluded.structure,other=excluded.other",
        (unit, split.measured_at, split.ready, split.changed, split.structure, split.other),
    )


def atomic_write(path: Path, data: bytes) -> None:
    """Replace the file with the data in one rename, so a reader sees the old or the new bytes only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as temporary:
        staged = Path(temporary.name)
        try:
            _ = temporary.write(data)
            temporary.flush()
            os.fsync(temporary.fileno())
        except BaseException:
            staged.unlink(missing_ok=True)
            raise
    try:
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def publication_path(repo: Path, name: str) -> Path:
    return Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-path", "style-" + name).strip())


@contextmanager
def publication_lock(repo: Path) -> Generator[None]:
    """Serialize checkpoint publication and main merges in the unit worktree."""
    with publication_path(repo, "publication.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextmanager
def record_lock(repo: Path) -> Generator[None]:
    """Run one record command at a time for the repository."""
    folder = ledger_location(repo).database.parent
    folder.mkdir(parents=True, exist_ok=True)
    with exclusive(folder / "record.lock"):
        yield


@contextmanager
def refill_lock(repo: Path) -> Generator[None]:
    """Retry merged claims and serialize selection before refill reads the board."""
    location = ledger_location(repo)
    folder = location.database.parent
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "refill.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if location.database.is_file():
            with Ledger(location.repo, location.database, common_directory=location.common_directory) as ledger:
                for line in ledger.retry_merged_berth_releases():
                    print(f"style_ledger: {line}", file=sys.stderr)
        yield


def _backup_input_stamp(path: Path) -> tuple[int, ...]:
    try:
        status = path.stat()
    except FileNotFoundError:
        return ()
    return (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns)


def backup_ledger(source: Path, destination: Path) -> None:
    """Back up the ledger with SQLite on a private copy of its database and journals."""
    source = source.resolve()
    inputs = (source, Path(f"{source}-wal"), Path(f"{source}-journal"))
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix="ledger-backup-") as directory:
        staging = Path(directory)
        copies = tuple(staging / path.name for path in inputs)
        for _ in range(5):
            before = tuple(map(_backup_input_stamp, inputs))
            if not before[0]:
                raise FileNotFoundError(source)
            try:
                for live, private, stamp in zip(inputs, copies, before, strict=True):
                    if stamp:
                        _ = shutil.copyfile(live, private)
                    else:
                        private.unlink(missing_ok=True)
            except FileNotFoundError:
                continue
            # SQLite recovers the copied journals. Changes during the copy require a new capture.
            if tuple(map(_backup_input_stamp, inputs)) == before:
                with (closing(sqlite3.connect(copies[0], timeout=BUSY_TIMEOUT_SECONDS)) as snapshot,
                      closing(sqlite3.connect(destination, timeout=BUSY_TIMEOUT_SECONDS)) as backup):
                    snapshot.backup(backup)
                return
    raise LedgerError(f"{source}: the ledger changed during backup; retry")


_PREVIEW = "style-ledger-preview"


def _report_bad_lease(folder: Path) -> None:
    """A busy lock or an invalid lease can stop removal before the owner check."""
    from scripts.lib import build_folders

    try:
        with build_folders.authorized_removal_parent(folder) as parent:
            pid = build_folders.folder_lease_fields(folder, parent=parent).get("pid")
    except FileNotFoundError:
        reason = "missing lease"
    except (OSError, ValueError, RuntimeError):
        reason = "unreadable lease"
    else:
        if type(pid) is int and 0 < pid <= 2**31 - 1:
            return
        reason = "lease has no valid owner"
    if folder.is_dir():
        print(f"Kept {folder}: {reason}", file=sys.stderr)


def remove_stopped_folders(parent: Path, matches: Callable[[str], bool]) -> None:
    """Keep each folder unless the locked lease proves that its owner exited."""
    from scripts.lib import build_folders

    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                if not matches(entry.name):
                    continue
                folder = Path(entry.path)
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    removed = build_folders.remove_build_folder(
                        folder, wait=False,
                        prepare_locked=lambda lease: lease.owner_state() is build_folders.LeaseOwnerState.ENDED)
                except (OSError, ValueError, RuntimeError):
                    removed = False
                if not removed:
                    _report_bad_lease(folder)
    except (OSError, ValueError, RuntimeError):
        return


def preview_capture(repository: str) -> Path:
    from scripts.lib import build_folders

    return build_folders.unit_folder(repository, f"{repository}-style") / "ledger-capture"


def remove_stopped_previews(capture: Path) -> None:
    """Check the first preview name and all numbered names before allocation."""
    remove_stopped_folders(capture, lambda name: name == _PREVIEW or (
        name.startswith(_PREVIEW + "-") and name.removeprefix(_PREVIEW + "-").isdecimal()))


@contextmanager
def preview_ledger(repo: Path, *, git_cache: GitReadCache | NoGitReadCache = _NO_GIT_READ_CACHE,
                   cleanup: bool = True) -> Generator[Ledger]:
    """Read and migrate a temporary copy without changing the stored ledger."""
    from scripts.lib import build_folders

    location = ledger_location(repo)
    repository = location.database.parent.name
    capture = preview_capture(repository)
    if cleanup:
        remove_stopped_previews(capture)
    with build_folders.tool_folder(_PREVIEW, capture) as directory:
        database = directory / "ledger.sqlite"
        if location.database.exists():
            backup_ledger(location.database, database)
        with Ledger(location.repo, database, git_cache=git_cache, common_directory=location.common_directory) as ledger:
            yield ledger


class LedgerArguments(argparse.Namespace):
    command: str = ""
    dry_run: bool = False
    stop_after_first: bool = False
    references: list[Path] = []
    repo: str = ""
    rule: str = ""
    path: str = ""
    commit: str = ""
    rule_blob: str = ""
    verdict: Verdict = "clean"
    input_scope: DeclaredInputScope | UndeclaredInputScope = UNDECLARED_INPUT_SCOPE
    reads: list[str] | NoReadFiles = NO_READ_FILES
    detail: str = ""
    ticket: str = ""
    worker: str = ""
    tip: str = ""
    style_branch: str | None = None
    tool: LintTool = "clippy"
    passed: str = "0"
    diagnostics: str = ""
    crate: str = ""
    json: bool = False
    action: str = ""
    id: str = ""
    unit: str = ""
    branch: str = ""
    kind: str = ""
    family: str = ""
    files: str = "[]"
    sites: str = "[]"
    cells: str = "[]"
    rules: str = "[]"
    checkpoint: str = ""
    to: str = ""
    merge_commit: str = ""
    branch_point: str = ""
    line: int = 0
    text: str = ""
    before: str = ""
    after: str = ""
    proposal: str = ""
    state: HeldStateName | None = None
    finding_ids: str = "[]"
    finding_id: str = ""
    finding: list[str] = []
    reason: str = ""
    site: str = ""
    idea: str = ""
    # `held built` takes more than one --id only with --commit.
    # `held unbuilt` always permits multiple ids.
    ids: list[str] = []
    merge: str | None = None
    session_dir: str = ""
    phase: str = ""
    by: str | None = None
    person: str | None = None


def _json_strings(serialized: str) -> list[str]:
    value = cast(object, json.loads(serialized))
    if not isinstance(value, list) or any(not isinstance(item, str) for item in cast(list[object], value)):
        raise LedgerError("expected a JSON list of strings")
    return cast(list[str], value)


def _json_cells(serialized: str) -> tuple[tuple[str, str], ...]:
    value = cast(object, json.loads(serialized))
    if not isinstance(value, list):
        raise LedgerError("expected a JSON list of [rule, path] pairs")
    cells: list[tuple[str, str]] = []
    for item in cast(list[object], value):
        if not isinstance(item, list):
            raise LedgerError("expected a JSON list of [rule, path] pairs")
        pair = cast(list[object], item)
        if len(pair) != 2 or not isinstance(pair[0], str) or not isinstance(pair[1], str):
            raise LedgerError("expected a JSON list of [rule, path] pairs")
        cells.append((pair[0], pair[1]))
    return tuple(cells)


def _json_sites(serialized: str) -> list[dict[str, object]]:
    value = cast(object, json.loads(serialized))
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in cast(list[object], value)):
        raise LedgerError("expected a JSON list of site objects")
    return cast(list[dict[str, object]], value)


def _held_json(finding: HeldFinding) -> dict[str, object]:
    result: dict[str, object] = asdict(finding)
    result["build_ticket"] = finding.build_ticket.ticket if isinstance(finding.build_ticket, BuildTicket) else ""
    result["state"] = held_state_name(finding.state)
    if isinstance(finding.state, (Filed, Built, Withdrawn)):
        result["proposal"] = str(finding.state.proposal) if isinstance(finding.state.proposal, Path) else ""
    if isinstance(finding.state, Withdrawn):
        # The judgment row is set for either verdict withdrawal.
        by = finding.state.by
        result["withdrawn_by"] = by.judgment_id if isinstance(by, (ExceptionVerdict, JudgedAgain)) else 0
        result["duplicate_of"] = by.finding_id if isinstance(by, DuplicateOf) else ""
        result["rule_changed_to"] = by.rule_blob if isinstance(by, RuleBodyChanged) else ""
        result["unfolded_at"] = by.at if isinstance(by, FoldUndone) else ""
    result["reading"] = reading_line(finding.state, finding.reading) if isinstance(finding.reading, ReadByPerson) else ""
    result["unwaived_by"] = finding.waive_undo.by if isinstance(finding.waive_undo, WaiveUndoneBy) else ""
    follow = finding.follow
    result["followed_from"] = f"{follow.from_path}:{follow.from_line}" if isinstance(follow, FollowedDeclaration) else ""
    result["followed_at"] = follow.commit if isinstance(follow, FollowedDeclaration) else ""
    result["declaration_gone_at"] = (finding.state.by.commit if isinstance(finding.state, Withdrawn)
                                     and isinstance(finding.state.by, DeclarationGone) else "")
    return result


def _reopen_hint(ledger: Ledger, finding: HeldFinding) -> None:
    writer = _inventory_writer() if style_config.ticket_source() is style_config.ReaderSource.RUST else None
    if writer is not None:
        try:
            if not _decision(writer, "finding-reopen-check", held_state_name(finding.state),
                             isinstance(finding.reading, ReadByPerson)):
                return
            tip = ledger.synced_commit()
            check = ledger.applied_check(finding, tip)
            match check:
                case RenameNotApplied():
                    proof = "not_applied"
                case AppliedInCode():
                    proof = "applied_in_code"
                case NoAppliedCheck():
                    proof = "no_applied_check"
                case OuterBindingBlocked():
                    proof = "blocked"
                case OuterBindingUnproved():
                    proof = "unproved"
            proposal = cast(Built, finding.state).proposal
            hint = _decision(writer, "finding-reopen-hint", proof, tip, str(proposal))
        except CheckCouldNotRun:
            raise
        except LedgerError:
            return
        if hint is not None:
            print(hint, file=sys.stderr)
        return
    # A repeated add leaves the built row unchanged. Reopen keeps a person's reading.
    # The add succeeded. Omit the hint if the ledger cannot check it.
    if not isinstance(finding.state, Built) or not isinstance(finding.reading, NotReadByPerson):
        return
    try:
        tip = ledger.synced_commit()
        check = ledger.applied_check(finding, tip)
    except GitReadFailed:
        raise
    except LedgerError:
        return
    if not isinstance(check, RenameNotApplied):
        return
    proposal = finding.state.proposal
    print(f"built, but not in the code at {tip[:7]}: run style_proposals.py reopen --all (issue {proposal})", file=sys.stderr)


def _merge_command(ledger: Ledger, ticket: str) -> None:
    merged = ledger.ticket_merge(ticket)
    rust = style_config.ticket_source() is style_config.ReaderSource.RUST
    pending_holder = ""
    blocked = None
    releases: tuple[HeldReservationRelease, ...] = ()
    if isinstance(merged, HeldReservationRelease):
        if not rust:
            print(f"style_ledger: {merged.line}; rerun ticket merge", file=sys.stderr)
            raise SystemExit(2)
        blocked = merged.line
    else:
        if isinstance(merged, MergedWithPendingHolderRelease):
            pending_holder = merged.line
            merged = merged.not_built
        for item in merged:
            print(not_built_line(ledger.repo, item))
        releases = ledger.release_merged_reservations(ticket)
    if rust:
        wake, lines, error = cast(tuple[bool, list[tuple[str, str]], str], _decision(
            _inventory_writer(), "pipeline-merge-output", blocked, pending_holder,
            [(r.line, r.still_held, r.holder_claim) for r in releases],
            0 if blocked is not None else len(ledger.sync_waits())))
        if wake:
            _wake_sync_waiters(ledger.repo, ticket)
        for stream, line in lines:
            print(line, file=sys.stderr if stream == "stderr" else sys.stdout)
        if error:
            raise LedgerError(error)
        return
    if ledger.sync_waits():
        _wake_sync_waiters(ledger.repo, ticket)
    release_errors: list[str] = []
    if pending_holder and all(release.line != pending_holder for release in releases):
        print(f"style_ledger: {pending_holder}", file=sys.stderr)
    for release in releases:
        if not release.still_held:
            print(release.line)
        elif release.holder_claim:
            print(f"style_ledger: {release.line}", file=sys.stderr)
        else:
            release_errors.append(f"{release.line}; rerun ticket merge")
    if release_errors:
        raise LedgerError("\n".join(release_errors))


def _wake_sync_waiters(repo: Path, ticket_id: str) -> None:
    scripts = Path(__file__).resolve().parents[1]
    try:
        result = subprocess.run([
            str(scripts / "lib/py"), str(scripts / "style/style_sync.py"),
            "wake-waiters", "--repo", str(repo), "--ticket", ticket_id,
        ], capture_output=True, text=True, check=False)
        if result.stdout:
            print(result.stdout, end="")
        if result.returncode:
            print("style_ledger: wake: " + " ".join(
                (result.stderr.strip() or f"style_sync.py exited {result.returncode}").splitlines(),
            ))
    except OSError as error:
        print("style_ledger: wake: " + " ".join(str(error).splitlines()))


@lru_cache(maxsize=None)
def _parser(prog: str) -> argparse.ArgumentParser:
    """Build the command parser once per program name; parsing does not change it."""
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    migrate = commands.add_parser("migrate-staff-ids")
    _ = migrate.add_argument("--repo", required=True)
    _ = migrate.add_argument("--reference", dest="references", type=Path, action="append", default=[])
    _ = migrate.add_argument("--stop-after-first", action="store_true")
    record = commands.add_parser("record")
    for field in ("rule", "path", "commit", "ticket", "worker"):
        _ = record.add_argument(f"--{field}", required=True)
    _ = record.add_argument("--rule-blob", default="")
    _ = record.add_argument("--verdict", choices=("clean", "fixed", "exception", "held", "waived", "removed"), required=True)
    _ = record.add_argument("--detail", default="")
    _ = record.add_argument("--input-scope", choices=tuple(DeclaredInputScope), type=DeclaredInputScope, default=UNDECLARED_INPUT_SCOPE)
    _ = record.add_argument("--reads", nargs="+", default=NO_READ_FILES)
    correction = commands.add_parser("correct-clean-to-held")
    for field in ("ticket", "rule", "path"):
        _ = correction.add_argument(f"--{field}", required=True)
    _ = correction.add_argument("--dry-run", action="store_true")
    candidate = commands.add_parser("candidate")
    for field in ("ticket", "site", "idea"):
        _ = candidate.add_argument(f"--{field}", required=True)
    lint = commands.add_parser("lint-record")
    _ = lint.add_argument("--tip", required=True)
    _ = lint.add_argument("--tool", choices=("clippy", "mend", "rustfmt"), required=True)
    _ = lint.add_argument("--passed", choices=("0", "1"), required=True)
    _ = lint.add_argument("--diagnostics", required=True)
    sync = commands.add_parser("set-tip")
    _ = sync.add_argument("--tip", required=True)
    _ = sync.add_argument("--style-branch", default=None)
    status = commands.add_parser("status")
    _ = status.add_argument("--rule", default="")
    _ = status.add_argument("--crate", default="")
    _ = status.add_argument("--json", action="store_true")
    summary = commands.add_parser("summary")
    _ = summary.add_argument("--json", action="store_true")
    reconcile = commands.add_parser("reconcile")
    _ = reconcile.add_argument("--branch-point", required=True)
    _ = reconcile.add_argument("--style-branch", required=True)
    for command in (record, correction, candidate, lint, sync, status, summary, reconcile):
        _ = command.add_argument("--repo", required=True)
    for name, actions in (
        ("ticket", ("add", "assign", "checkpoint", "restore-checkpoint", "merge", "drop", "open", "yield", "refuse")),
        ("handoff", ("add", "send", "reroute", "merged", "pending")),
        ("tip", ("seen", "done")),
        ("held", ("add", "need", "replace", "file", "waive", "built", "unbuilt", "list", "recheck-merged", "fold-test-files",
                  "unfold-test-files")),
    ):
        group = commands.add_parser(name)
        _ = group.add_argument("--repo", default=argparse.SUPPRESS)
        children = group.add_subparsers(dest="action", required=True)
        for action in actions:
            command = children.add_parser(action)
            _ = command.add_argument("--repo", default=argparse.SUPPRESS)
            if name == "ticket":
                if action == "open":
                    _ = command.add_argument("--unit", required=True)
                else:
                    _ = command.add_argument("--id", required=True)
                if action == "add":
                    for field in ("unit", "family", "crate", "files", "rules"):
                        _ = command.add_argument(f"--{field}", required=True)
                    _ = command.add_argument("--kind", choices=("read", "listed", "structure", "proposal"), required=True)
                    _ = command.add_argument("--rule", default="")
                    _ = command.add_argument("--sites", default="[]")
                    _ = command.add_argument("--cells", default="[]")
                    _ = command.add_argument("--proposal", default="")
                    _ = command.add_argument("--finding-ids", default="[]")
                elif action == "assign":
                    _ = command.add_argument("--branch", required=True)
                elif action == "checkpoint":
                    _ = command.add_argument("--commit", required=True)
                    _ = command.add_argument("--session-dir", default="")
                    _ = command.add_argument("--phase", default="")
                elif action == "yield":
                    target = command.add_mutually_exclusive_group(required=True)
                    _ = target.add_argument("--path")
                    _ = target.add_argument("--finding", action="append")
                elif action == "refuse":
                    _ = command.add_argument("--finding", action="append", required=True)
                    _ = command.add_argument("--by", required=True)
                    _ = command.add_argument("--reason", required=True)
            elif name == "handoff":
                if action != "pending":
                    _ = command.add_argument("--checkpoint", required=True)
                if action in ("send", "reroute"):
                    _ = command.add_argument("--to", required=True)
                elif action == "merged":
                    _ = command.add_argument("--merge-commit", default="")
            elif name == "tip":
                _ = command.add_argument("--tip", required=True)
            elif action == "add":
                for field in ("rule", "path", "text", "rule-blob", "ticket"):
                    _ = command.add_argument(f"--{field}", required=True)
                _ = command.add_argument("--before", required=True, help="The whole span to replace. " + FINDING_REPLACEMENT_GUIDANCE)
                _ = command.add_argument("--after", required=True, help=FINDING_REPLACEMENT_GUIDANCE)
                _ = command.add_argument("--line", type=int, required=True)
                _ = command.add_argument("--kind", choices=("rename", "type", "restructure"), required=True)
            elif action == "need":
                _ = command.add_argument("--finding", dest="finding_id", required=True)
                _ = command.add_argument("--path", required=True)
            elif action == "list":
                _ = command.add_argument("--state", choices=("unfiled", "filed", "waived", "built", "withdrawn"), default=None)
                _ = command.add_argument("--json", action="store_true")
            elif action in ("built", "unbuilt"):
                _ = command.add_argument("--id", dest="ids", action="append", required=True)
                if action == "built":
                    _ = command.add_argument("--commit", dest="merge", default=None)
                _ = command.add_argument("--by", required=action == "unbuilt", default=None)
            elif action not in ("recheck-merged", "fold-test-files", "unfold-test-files"):
                _ = command.add_argument("--id", required=True)
                if action == "file":
                    _ = command.add_argument("--proposal", required=True)
                elif action == "replace":
                    _ = command.add_argument("--after", required=True)
                    _ = command.add_argument("--person", default=None)
                elif action == "waive":
                    actor = command.add_mutually_exclusive_group(required=True)
                    _ = actor.add_argument("--ticket", default="")
                    _ = actor.add_argument("--person", default=None)
    return parser


def load_action_modules(*names: str) -> None:
    """Load deferred imports before a long command can span a checkout update."""
    for name in names:
        _ = import_module(f"scripts.{name}")


def load_decision_modules() -> None:
    """Load what a long command needs to read or change a moved decision. The source route needs nothing more."""
    if proposal_issue.moved():
        load_action_modules("review_links.moved_saves", "production.family_move", "production.obsolete_records",
                            "production.the_list")


def main() -> None:
    parser = _parser(os.path.basename(sys.argv[0]))
    args = parser.parse_args(namespace=LedgerArguments())
    if not args.repo:
        parser.error("--repo is required")
    if args.command == "held" and args.action in ("built", "unbuilt"):
        # A blank name is a prefix of every finding.
        if any(not name.strip() for name in args.ids):
            parser.error(f"held {args.action} --id requires a finding id")
        if args.action == "built" and args.merge is None and len(args.ids) > 1:
            parser.error("held built takes more than one --id only with --commit")
        if args.action == "built" and args.merge is None and args.by is not None:
            parser.error("held built --by requires --commit")
        if args.by is not None and not args.by.strip():
            parser.error(f"held {args.action} --by requires a name")
    if args.command == "ticket" and args.action == "checkpoint" and bool(args.session_dir) != bool(args.phase):
        parser.error("ticket checkpoint takes --session-dir and --phase together")
    if args.command == "held" and args.action in ("add", "replace", "built", "unbuilt", "recheck-merged"):
        load_action_modules("lib.unit_runs", "production.unit_names")
    try:
        access = (LedgerAccess.HELD_CORRECTION_PREVIEW
                  if args.command == "correct-clean-to-held" and args.dry_run else LedgerAccess.READ_WRITE)
        repo = Path(args.repo)
        lock = record_lock(repo) if args.command == "record" else nullcontext()
        with lock, open_ledger(repo, access=access) as ledger:
            if args.command == "migrate-staff-ids":
                changes = ledger.migrate_staff_ids(references=tuple(args.references), stop_after_first=args.stop_after_first)
                print("\n".join(changes) if changes else "unchanged")
            elif args.command == "correct-clean-to-held":
                mode = HeldCellCorrectionMode.PREVIEW if args.dry_run else HeldCellCorrectionMode.APPLY
                print(held_cell_correction_line(ledger.correct_clean_to_held(args.ticket, args.rule, args.path, mode=mode)))
            elif args.command == "set-tip":
                ledger.set_tip(args.tip, args.style_branch)
            elif args.command == "record" and args.verdict == "removed":
                print(removed_line(ledger.record_removed(args.rule, args.path, args.commit, args.rule_blob, args.detail, args.ticket,
                                                         args.worker, input_scope=args.input_scope, reads=args.reads)))
            elif args.command == "record":
                ledger.record(args.rule, args.path, args.commit, args.rule_blob, args.verdict, args.detail, args.ticket, args.worker,
                              input_scope=args.input_scope, reads=args.reads)
            elif args.command == "candidate":
                path, separator, line = args.site.rpartition(":")
                if not separator or not path or not line.isdecimal():
                    raise LedgerError("candidate --site must be <path>:<line>")
                ledger.record_candidate(args.ticket, path, int(line), args.idea)
            elif args.command == "lint-record":
                value = cast(object, json.loads(Path(args.diagnostics).read_text()))
                if not isinstance(value, dict) or any(not isinstance(key, str) or type(count) is not int or count < 0
                                                      for key, count in cast(dict[object, object], value).items()):
                    raise LedgerError("diagnostics must be an object of file paths to nonnegative counts")
                ledger.lint_record(args.tip, args.tool, args.passed == "1", cast(dict[str, int], value))
            elif args.command == "status":
                scope = CrateCoverage(args.crate) if args.crate else WholeRepository()
                ledger.status(args.rule or None, scope, args.json)
            elif args.command == "summary":
                result = ledger.summary().to_json()
                if args.json:
                    print(json.dumps(result, sort_keys=True))
                else:
                    for key, value in result.items():
                        print(f"{key}: {value}")
            elif args.command == "reconcile":
                for change in ledger.reconcile(args.branch_point, args.style_branch or ""):
                    print(change)
            elif args.command == "ticket":
                if args.action == "add":
                    ledger.ticket_add(args.id, str(command_ticket_holder(args.unit, ledger).id), cast(TicketKind, args.kind), args.family, args.crate,
                                      _json_strings(args.files), _json_strings(args.rules), args.rule, _json_sites(args.sites), args.proposal, _json_cells(args.cells), tuple(_json_strings(args.finding_ids)))
                elif args.action == "assign":
                    ledger.ticket_assign(args.id, args.branch)
                elif args.action == "checkpoint":
                    ledger.ticket_checkpoint(args.id, args.commit, args.session_dir, args.phase)
                elif args.action == "restore-checkpoint":
                    ledger.ticket_restore_checkpoint(args.id)
                elif args.action == "merge":
                    _merge_command(ledger, args.id)
                elif args.action == "drop":
                    ledger.ticket_drop(args.id)
                elif args.action == "yield":
                    if args.finding:
                        for item in ledger.ticket_yield_findings(args.id, args.finding):
                            print(f"yielded {item.finding_id}: {item.reason}")
                    else:
                        for finding_id in ledger.ticket_yield(args.id, args.path):
                            print(f"yielded {finding_id}: it stays filed for a later ticket")
                elif args.action == "refuse":
                    _ = ledger.ticket_refuse(args.id, args.finding, args.by or "", args.reason)
                    print(f"{args.id}: named findings refused; remaining findings kept")
                else:
                    for ticket in ledger.ticket_open(str(command_ticket_holder(args.unit, ledger).id)):
                        print(json.dumps(ticket, sort_keys=True))
            elif args.command == "handoff":
                if args.action == "add":
                    ledger.handoff_add(args.checkpoint)
                elif args.action == "send":
                    ledger.handoff_send(args.checkpoint, args.to)
                elif args.action == "reroute":
                    ledger.handoff_reroute(args.checkpoint, args.to)
                elif args.action == "merged":
                    ledger.handoff_merged(args.checkpoint, args.merge_commit)
                else:
                    pending = ledger.pending_handoffs()
                    if not pending:
                        print("no pending hand-offs")
                    for handoff in pending:
                        print(json.dumps(handoff, sort_keys=True))
            elif args.command == "tip":
                if args.action == "seen":
                    seen = ledger.tip_seen(args.tip)
                    print("new" if isinstance(seen, UnseenTip) else "seen" if seen == "linted"
                          else f"seen ({seen}: synced with no lint run)")
                else:
                    ledger.tip_done(args.tip)
            elif args.command == "held":
                if args.action == "add":
                    finding = ledger.hold(args.rule, args.path, args.line, args.text, cast(FindingKind, args.kind),
                                          args.before, args.after, args.rule_blob, args.ticket)
                    print(finding.finding_id)
                    _reopen_hint(ledger, finding)
                elif args.action == "need":
                    ledger.finding_need(args.finding_id, args.path)
                elif args.action == "replace":
                    person: WaiveUndo = WaiveUndoneBy(args.person.strip()) if args.person is not None else NoWaiveUndo()
                    print(ledger.replace_held(args.id, args.after, person).finding_id)
                elif args.action == "file":
                    ledger.file_held(args.id, Path(args.proposal))
                elif args.action == "waive":
                    waive_actor: WaiveActor = WaiveByPerson(args.person.strip()) if args.person is not None else WaiveByUnit(args.ticket.strip())
                    ledger.waive_held(args.id, waive_actor)
                elif args.action == "built":
                    if args.merge is None:
                        ledger.mark_built(args.ids[0])
                    else:
                        reading: PersonReading = ReadByPerson(args.by.strip()) if args.by is not None else NotReadByPerson()
                        for item in ledger.mark_built_at_merge(tuple(args.ids), args.merge, reading):
                            print(built_at_merge_line(item))
                elif args.action == "unbuilt":
                    person_reading = ReadByPerson(cast(str, args.by).strip())
                    for finding_id in ledger.mark_unbuilt(tuple(args.ids), person_reading):
                        print(f"unbuilt {finding_id}, read by {person_reading.by}")
                elif args.action == "fold-test-files":
                    folded = ledger.fold_test_files()
                    for group in folded:
                        print(f"folded {group.rule} {group.path}: {group.before} -> 1 ({group.finding_id}) in {group.declaring_file}")
                    print(f"folded {len(folded)} files: {sum(group.before for group in folded)} -> {len(folded)} findings")
                elif args.action == "unfold-test-files":
                    unfolded = ledger.unfold_test_files()
                    for item in unfolded.rules:
                        print(unfolded_line(item))
                    print(unfolded.status)
                elif args.action == "recheck-merged":
                    for item in ledger.recheck_merged_findings():
                        print(not_built_line(ledger.repo, item))
                else:
                    findings = ledger.held_findings(HeldFindingsInState(args.state) if args.state else AllHeldFindings())
                    if args.json:
                        print(json.dumps([_held_json(finding) for finding in findings], sort_keys=True))
                    else:
                        for finding in findings:
                            details = ([followed_line(finding.follow)] if isinstance(finding.follow, FollowedDeclaration) else []) + (
                                [withdrawn_line(finding.state.by)] if isinstance(finding.state, Withdrawn) else []) + (
                                [reading_line(finding.state, finding.reading)] if isinstance(finding.reading, ReadByPerson) else []) + (
                                [f"unwaived by {finding.waive_undo.by}"] if isinstance(finding.waive_undo, WaiveUndoneBy) else [])
                            print("\t".join([finding.finding_id, finding.rule, f"{finding.path}:{finding.line}",
                                             held_state_name(finding.state), *details]))
    except (LedgerError, rule_catalog.RuleValidationError, OSError, sqlite3.Error, ValueError) as error:
        parser.exit(2, f"style_ledger: {error}\n")


if __name__ == "__main__":
    main()
