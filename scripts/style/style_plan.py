#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Select available style work and refill a unit's standing plan."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fcntl
import json
import math
import os
import posixpath
import re
import select
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
from collections import Counter, defaultdict
from collections.abc import Callable, Generator, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum
from functools import cached_property
from itertools import accumulate
from io import BytesIO
from pathlib import Path, PurePosixPath

from types import MappingProxyType
from typing import IO, Literal, TextIO, TypedDict, assert_never, cast, override

SCRIPTS = Path(__file__).resolve().parents[1]

from scripts.lib import berth_board
from scripts.lib.git_blob import git_blob_id
from scripts.lib.process_failure import failure_detail
from scripts.style import declarations, finding_sites
from scripts.style.git_process import GitBlob, GitReadFailed, read_batch_blob, run_git
from scripts.style import mechanical_classes
from scripts.style.approved_renames import (BindingProof, AppliedInCode, AppliedCheck, AppliedInlineModuleRename, ApprovedRename, BindingRename, Declarations,
                              DefaultModulePath, FileRename, Folder, InlineModule, LiteralModulePath, MissingFile, ModuleDeclaration,
                              ModuleDeclarations, NoAppliedCheck, OuterBindingBlocked, OuterBindingUnproved, RenameNotApplied,
                              UncertainDeclarationPath, UncertainScan, UnreadableDeclarationText, applied_check, approved_rename,
                              binding_rename, binding_rename_check, binding_admission_check, declaration_sites, enclosing,
                              inline_modules, module_name)
from scripts.style import rules, style_config
from scripts.style import style_ledger
from scripts.style import style_reader
from scripts.style import style_next_adapter, style_stage_times
from scripts.style.refill_findings import FindingFootprint, decode_proof, encode_proof, proof_types
from scripts.style.style_ledger import (PendingPublication, SplitDeadline as SplitDeadline,
                                       SplitTimedOut as SplitTimedOut, atomic_write, publication_lock, publication_path)
from scripts.style import approved_renames
from scripts.style import style_footprint
from scripts.style import style_proposals
from scripts.production.issues import Issue, frontmatter
from scripts.production import record_store, session_staff, staff
from scripts.production.production_doc import Refusal
from scripts.production.proposal_issue import ApprovedDecision, DecisionStores, decision_answer, require_generated_body, staff_reference
from scripts.style.unit_files import UnitWorktree, changed_files, git, report_unit_problems_once, unit_file_holders, unit_worktrees
from scripts.style.unit_plans import (AllCrates, PilotScope, crate_in_scope, delegation_context, family_plan_texts, family_pilot_scopes,
                        parse_pilot_scope, unit_plan_path)

FAMILIES: tuple[rules.Family, ...] = ("modules", "names", "values", "types")
_ALL_CRATES = AllCrates()
_NO_FIRST_FILES: frozenset[str] = frozenset()
_ALL_FAMILY_SCOPES: Mapping[rules.Family, PilotScope] = MappingProxyType(
    {family: _ALL_CRATES for family in FAMILIES})


def parse_first_files(text: str) -> frozenset[str]:
    """Read the optional file priority line in the plan's Delegation Context."""
    lines = [match.group(1) for match in re.finditer(
        r"(?m)^\s*(?:- )?\*\*First files:\*\*[^\S\n]*(.*)$", delegation_context(text))]
    if not lines:
        return frozenset()
    if len(lines) > 1:
        raise style_ledger.LedgerError("first files has more than one line")
    paths: set[str] = set()
    for entry in lines[0].split(","):
        path = entry.strip()
        if not path:
            raise style_ledger.LedgerError("first files has empty entry")
        if PurePosixPath(path).is_absolute():
            raise style_ledger.LedgerError(f"first files has absolute path {path}")
        if path in paths:
            raise style_ledger.LedgerError(f"first files has duplicate path {path}")
        paths.add(path)
    return frozenset(paths)


@dataclass(frozen=True)
class UnitPlanSettings:
    pilot_scope: PilotScope
    first_files: frozenset[str]


def unit_plan_settings(text: str, repo: Path) -> UnitPlanSettings:
    return UnitPlanSettings(parse_pilot_scope(text, repo), parse_first_files(text))


def family_plan_settings(doc: Path, repo: Path, *, unit: str = "") -> Mapping[rules.Family, UnitPlanSettings]:
    """Parse selection settings only for the units whose queue is requested."""
    owned = style_config.read_config(doc).assignment(unit).families if unit else FAMILIES
    return {family: unit_plan_settings(text, repo) if isinstance(text, str)
            else UnitPlanSettings(AllCrates(), frozenset())
            for family, text in family_plan_texts(doc).items()
            if family in owned}


@dataclass(frozen=True)
class FamilyIdleReason:
    family: rules.Family
    reason: str


@dataclass(frozen=True)
class PhaseWritten:
    ticket_id: str
    unclassified: int = field(default=0, compare=False)


@dataclass(frozen=True)
class Resumed:
    ticket_id: str


@dataclass(frozen=True)
class PhasesReady:
    written: tuple[str, ...]
    resumed: tuple[str, ...]
    unclassified: int = 0


@dataclass(frozen=True)
class RepairFirst:
    pass


@dataclass(frozen=True)
class WaitingForMerge:
    ticket_id: str
    checkpoint: str
    reason: str = ""
    families: tuple[FamilyIdleReason, ...] = field(default=(), compare=False)


@dataclass(frozen=True)
class WaitingForSync:
    unclassified: int
    reason: str = ""
    families: tuple[FamilyIdleReason, ...] = field(default=(), compare=False)


@dataclass(frozen=True)
class WaitingForStructure:
    crates: tuple[str, ...]
    unclassified: int
    families: tuple[FamilyIdleReason, ...] = field(default=(), compare=False)


@dataclass(frozen=True)
class SyncNeeded:
    reason: str


@dataclass(frozen=True)
class SyncNotNeeded:
    pass


@dataclass(frozen=True)
class MainChanges:
    pushed_tip: str
    paths: frozenset[str] = frozenset()


@dataclass(frozen=True)
class UnknownMainChanges:
    reason: str


def main_changes(ledger: style_ledger.Ledger, branch_point: str, tip: str) -> MainChanges | UnknownMainChanges:
    """Read every commit's touched paths once; endpoint diffs would miss edits later reverted on main."""
    repo = ledger.repo
    try:
        main = style_ledger.pushed_branch_point_tip(repo, branch_point)
        # A synced style tip can already contain main, without main containing that style tip.
        for older, newer in ((main, tip), (tip, main)):
            ancestry = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", older, newer],
                                      capture_output=True, text=True, check=False)
            if ancestry.returncode == 0:
                if older == main:
                    return MainChanges(main)
                break
            if ancestry.returncode != 1:
                return UnknownMainChanges(ancestry.stderr.strip() or "git ancestry check failed")
        else:
            return UnknownMainChanges("synced tip is not an ancestor of main")
        changes = subprocess.run(
            ["git", "-C", str(repo), "log", "--format=", "--name-status", "-z",
             "--no-ext-diff", "--no-textconv", "--no-relative", "--no-renames",
             "--diff-merges=first-parent", f"{tip}..{main}", "--"],
            capture_output=True, check=False,
        )
        if changes.returncode or changes.stderr:
            return UnknownMainChanges(os.fsdecode(changes.stderr).strip() or "git touched-path read failed")
        fields = changes.stdout.split(b"\0")
        paths: set[str] = set()
        index = 0
        while index < len(fields) - 1:
            status = fields[index].lstrip(b"\n")
            if status.startswith((b"R", b"C")):
                return UnknownMainChanges("rename or copy in main range")
            if status not in (b"A", b"M", b"D", b"T") or index + 1 >= len(fields) - 1 or not fields[index + 1]:
                return UnknownMainChanges("unrecognized git name-status output")
            raw_path = fields[index + 1]
            path = os.fsdecode(raw_path)
            if os.fsencode(path) != raw_path:
                return UnknownMainChanges("unrepresentable git path")
            # Ledger paths cross a UTF-8 text boundary; refuse surrogate escapes there.
            _ = path.encode("utf-8")
            paths.add(path)
            index += 2
        if fields[-1]:
            return UnknownMainChanges("unterminated git name-status output")
        return MainChanges(main, frozenset(paths))
    except (OSError, ValueError, style_ledger.LedgerError, subprocess.CalledProcessError) as error:
        return UnknownMainChanges(str(error))


def ticket_sync_check(changes: MainChanges | UnknownMainChanges, files: tuple[str, ...]) -> SyncNeeded | SyncNotNeeded:
    if isinstance(changes, UnknownMainChanges):
        return SyncNeeded(f"touched set unknown: {changes.reason}")
    touched = sorted(changes.paths.intersection(files))
    if not touched:
        return SyncNotNeeded()
    paths = ", ".join(touched[:3])
    if len(touched) > 3:
        paths += f" +{len(touched) - 3}"
    return SyncNeeded(f"main touched {paths}")


def ticket_sync_wait(ledger: style_ledger.Ledger, changes: MainChanges | UnknownMainChanges,
                     kind: str, crate: str, rule: str, files: tuple[str, ...],
                     findings: tuple[style_ledger.HeldFinding, ...] = (),
                     main_edits: EditedFiles | None = None) -> WaitingForSync | SyncNotNeeded:
    # Structure tickets read source and never edit it, even when main has moved.
    if kind == "structure":
        return SyncNotNeeded()
    # Only the selected proposal needs a footprint at main, where new callers may have appeared.
    if isinstance(changes, MainChanges) and changes.paths and findings:
        try:
            edits = main_edits or EditedFiles(ledger.repo, ledger, UnitBranchTip(changes.pushed_tip), FootprintRole.MAIN)
            files = tuple(dict.fromkeys((*files, *(path for finding in findings for path in edits.of(finding)))))
        except (OSError, ValueError, style_ledger.LedgerError, subprocess.CalledProcessError) as error:
            changes = UnknownMainChanges(f"cannot read selected footprint at main: {error}")
    check = ticket_sync_check(changes, files)
    if isinstance(check, SyncNeeded):
        label = " ".join(filter(None, (kind, crate, rule)))
        return WaitingForSync(0, f"{label}: {check.reason}")
    return check


@dataclass(frozen=True)
class MergeStyleBranchFirst:
    """No ticket is left, and a judgment in the unit tip saw the inputs of each of these cells that the tip has.

    The pushed style tip holds the unit tip and changes those inputs, so a fast-forward to it lets refill issue them.
    """

    cell_count: int
    unit_tip: str
    style_branch: str
    families: tuple[FamilyIdleReason, ...] = field(default=(), compare=False)


@dataclass(frozen=True)
class UnitNeedsSyncedTip:
    """The unit tip lacks the synced tip, which the pushed style branch contains."""

    unit_tip: str
    synced_tip: str
    families: tuple[FamilyIdleReason, ...] = field(default=(), compare=False)


@dataclass(frozen=True)
class UnitBranchTip:
    """The commit where the unit's next ticket starts."""

    commit: str


@dataclass(frozen=True)
class NoUnitBranch:
    """The unit has no branch yet, so no cell was judged at its tip."""


UnitBase = UnitBranchTip | NoUnitBranch


class FootprintRole(Enum):
    """Which commit a footprint reader reads, so readers at different commits keep separate stored footprints."""

    UNIT = "unit"
    MAIN = "main"
    CHECKPOINT = "checkpoint"
    TICKET_BASE = "ticket-base"


def unit_base(repo: Path, branch: str) -> UnitBase:
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet",
         f"refs/heads/{branch.removeprefix('refs/heads/')}^{{commit}}"],
        capture_output=True, text=True, check=False,
    )
    return UnitBranchTip(result.stdout.strip()) if result.returncode == 0 else NoUnitBranch()


@dataclass(frozen=True)
class UnsyncedChange:
    """The newest commit on the unit base, not in the synced tip, that changed path."""

    path: str
    commit: str

    def line(self, tip: str) -> str:
        return f"{self.path} changed in {self.commit[:7]}, not in the synced tip {tip[:7]}"


def unsynced_changes(repo: Path, base: UnitBase, tip: str) -> Mapping[str, UnsyncedChange]:
    """The files that commits on the unit base, not in the synced tip, changed, by path.

    The ledger reads a file's sites and cells at the synced tip, so a ticket on such a file would start from other
    lines. A merge counts for a file only where it differs from each of its parents.
    """
    if isinstance(base, NoUnitBranch):
        return {}
    changes: dict[str, UnsyncedChange] = {}
    commit, first = "", False
    # Newest first. `-z` ends the `\x01<commit>` field and each path with NUL, and puts one newline before only the
    # first path of a commit, so only that path loses one leading newline.
    for field in git(repo, "log", "-z", "--format=%x01%H", "--name-only", "--no-renames", "--diff-merges=dense-combined",
                     f"{tip}..{base.commit}").split("\0"):
        if field.startswith("\x01"):
            commit, first = field[1:], True
        elif field:
            path = field.removeprefix("\n") if first else field
            first = False
            _ = changes.setdefault(path, UnsyncedChange(path, commit))
    return changes


@dataclass(frozen=True)
class TicketSelection:
    kind: style_ledger.TicketKind
    family: rules.Family
    crate: str
    files: tuple[str, ...]
    rules: tuple[str, ...]
    rule: str = ""
    sites: tuple[style_ledger.ListedSite, ...] = ()
    cells: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class BusyFiles:
    board: berth_board.Board
    paths: frozenset[str]
    crate_roots: frozenset[str] = frozenset()

    def contains(self, path: str) -> bool:
        return (path in self.paths or any(PurePosixPath(path).is_relative_to(root) for root in self.crate_roots)
                or any(reservation.blocks(path) for reservation in self.board.reservations()))


NextPhase = (PhaseWritten | Resumed | PhasesReady | RepairFirst | WaitingForMerge | WaitingForSync | WaitingForStructure
             | MergeStyleBranchFirst | UnitNeedsSyncedTip | berth_board.BoardUnavailable)


def style_document(repo: Path, unit: str = "") -> Path:
    record = staff.snapshot()
    if unit:
        return style_config.config_for_unit(unit, record).route.doc
    for row in record.find(kind="unit"):
        try:
            config = style_config.config_for_unit(row, record)
        except style_config.StyleConfigError:
            continue
        if git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir") == git(
                config.route.checkout, "rev-parse", "--path-format=absolute", "--git-common-dir"):
            return config.route.doc
    raise style_ledger.LedgerError(f"{repo}: no configured style production")


def busy_files(repo: Path, doc: Path, ledger: style_ledger.Ledger, unit: str, board: berth_board.Board) -> BusyFiles:
    holders = unit_file_holders(repo, doc, ledger, unit)
    # Worktree changes and reservations use the same busy files.
    # Expand every other open ticket with the ledger's no-overlap proof, rather than
    # maintaining a selection-specific approximation of widened paths and references.
    busy = {path for paths in holders.values() for path in paths}
    roots: set[str] = set()
    for ticket in ledger.open_tickets():
        if ticket["unit"] != unit:
            reservation = ledger.open_ticket_reservation(ticket)
            busy.update(reservation.paths)
            roots.update(reservation.crate_roots)
    return BusyFiles(board, frozenset(busy), frozenset(roots))


def approved_rename_pairs(findings: tuple[style_ledger.HeldFinding, ...], *,
                          inline_pairs: tuple[ApprovedRename, ...] = ()) -> tuple[ApprovedRename, ...]:
    pairs = list(inline_pairs)
    for finding in findings:
        # A file rename's edits in other files are judged by approved_module_file.
        if approved_renames.stated_file_renames(finding.kind, finding.path, finding.after, before=finding.before):
            continue
        pair = approved_rename(finding.kind, finding.before, finding.after)
        if isinstance(pair, ApprovedRename):
            pairs.append(pair)
        elif finding.kind != "rename":
            # A type or restructure finding can change code that no pair proves, so no reference edit is approved.
            return ()
        # A rename with no qualified pair (a bare name, a field or prose) approves no reference edit of its own.
    return tuple(pairs)


def modified_reference_files(repo: Path) -> frozenset[str]:
    """Accept only in-place edits in both the index and the worktree."""
    entries = iter(git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all").split("\0"))
    modified: set[str] = set()
    rejected: set[str] = set()
    for entry in entries:
        if not entry:
            continue
        status, path = entry[:2], entry[3:]
        if "R" in status or "C" in status:
            rejected.update((path, next(entries)))
        elif status in {" M", "M ", "MM"}:
            modified.add(path)
        else:
            rejected.add(path)
    return frozenset(modified - rejected)


def use_reference_parents(words: tuple[str, ...]) -> dict[int, str]:
    """Associate a use leaf with the path that owns its brace group."""
    parents: dict[int, str] = {}
    cursor = 0
    while cursor < len(words):
        if words[cursor] != "use":
            cursor += 1
            continue
        cursor += 1
        groups: list[str] = []
        while cursor < len(words) and words[cursor] != ";":
            word = words[cursor]
            if word == "{":
                parent = words[cursor - 2] if cursor >= 2 and words[cursor - 1] == "::" else ""
                groups.append(parent)
            elif word == "}":
                if groups:
                    _ = groups.pop()
            elif style_footprint.IDENTIFIER.fullmatch(word):
                previous = words[cursor - 1] if cursor else ""
                following = words[cursor + 1] if cursor + 1 < len(words) else ""
                if previous != "as" and following != "::":
                    if previous == "::" and cursor >= 2:
                        parents[cursor] = words[cursor - 2]
                    elif groups and previous in {"{", ","}:
                        parents[cursor] = groups[-1]
            cursor += 1
    return parents


def approved_reference_qualifier(
    words: tuple[str, ...], index: int, use_parents: Mapping[int, str], pair: ApprovedRename,
) -> bool:
    parent = words[index - 2] if index >= 2 and words[index - 1] == "::" else use_parents.get(index, "")
    return parent != "Self" and parent == pair.parent


def unique_rename_mentions(
    repo: Path, pairs: tuple[ApprovedRename, ...], finding_files: set[str],
) -> frozenset[ApprovedRename]:
    """Prove which bare names refer only to the approved item at HEAD."""
    unique = set(pairs)
    matching = subprocess.run(
        ["git", "-C", str(repo), "grep", "-l", "-z", "-w",
         *(argument for pair in pairs for argument in ("-e", pair.old)), "HEAD", "--", "*.rs"],
        capture_output=True, text=True, check=False,
    )
    if matching.returncode == 1:
        return frozenset(unique)
    if matching.returncode:
        return frozenset()
    for entry in matching.stdout.split("\0"):
        if not entry:
            continue
        path = entry.removeprefix("HEAD:")
        source = style_footprint.tokens(git(repo, "show", f"HEAD:{path}"))
        if any(token.kind == "unknown" for token in source):
            return frozenset()
        words = tuple(token.value for token in source)
        use_parents = use_reference_parents(words)
        for pair in tuple(unique):
            found = declaration_sites(words, path, pair, pair.old) if path in finding_files else UncertainScan()
            declarations = found.sites if isinstance(found, Declarations) else frozenset[int]()
            for index, token in enumerate(source):
                if token.kind != "identifier" or token.value != pair.old:
                    continue
                if approved_reference_qualifier(words, index, use_parents, pair):
                    continue
                if path in finding_files:
                    if index >= 2 and words[index - 2:index] == ("Self", "::"):
                        continue
                    if index in declarations:
                        continue
                unique.discard(pair)
                break
    return frozenset(unique)


def approved_word_swaps(
    before: str, after: str, pairs: tuple[ApprovedRename, ...], unique: frozenset[ApprovedRename],
) -> bool:
    """Keep each text part exact except for approved whole identifier words."""
    parts = r"[A-Za-z0-9_]+|[^A-Za-z0-9_]+"
    old, new = tuple(re.finditer(parts, before)), tuple(re.finditer(parts, after))
    if len(old) != len(new):
        return False
    for left, right in zip(old, new, strict=True):
        if left[0] == right[0]:
            continue
        qualifier = re.search(r"(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_]*)\s*::\s*$", before[:left.start()])
        if not any(left[0] == pair.old and right[0] == pair.new
                   and (qualifier[1] == pair.parent if qualifier else pair in unique) for pair in pairs):
            return False
    return True


def approved_reference_tokens(
    before: str, after: str, pairs: tuple[ApprovedRename, ...], unique: frozenset[ApprovedRename],
) -> bool:
    try:
        old, new = style_footprint.token_spans(before), style_footprint.token_spans(after)
    except style_footprint.UnreadableTokenSpans:
        return False
    if (before == after or len(old) != len(new)
            or len(old) != len(style_footprint.tokens(before))
            or len(new) != len(style_footprint.tokens(after))):
        return False
    words = tuple(span.token.value for span in old)
    use_parents = use_reference_parents(words)
    old_cursor = new_cursor = 0
    for index, (span, target) in enumerate(zip(old, new, strict=True)):
        # Gaps contain only comments and whitespace; literals stay code tokens.
        if not approved_word_swaps(before[old_cursor:span.start], after[new_cursor:target.start], pairs, unique):
            return False
        old_cursor, new_cursor = span.end, target.end
        if span.token == target.token:
            continue
        if span.token.kind != "identifier" or target.token.kind != "identifier":
            return False
        if not any(pair.old == span.token.value and pair.new == target.token.value
                   and approved_reference_qualifier(words, index, use_parents, pair) for pair in pairs):
            return False
    return approved_word_swaps(before[old_cursor:], after[new_cursor:], pairs, unique)


@dataclass(frozen=True)
class UnreadableText:
    """The file is not at HEAD, or the HEAD file or the worktree file is not UTF-8 text the gate can read."""


def head_and_worktree(repo: Path, head_path: str, target: Path) -> tuple[str, str] | UnreadableText:
    """The text of the file at head_path in HEAD, and the text of the worktree file at target."""
    result = subprocess.run(["git", "-C", str(repo), "show", f"HEAD:{head_path}"], capture_output=True, check=False)
    if result.returncode:
        return UnreadableText()
    try:
        return result.stdout.decode("utf-8"), target.read_bytes().decode("utf-8")
    except (OSError, UnicodeError):
        return UnreadableText()


def approved_reference_file(
    repo: Path, path: str, pairs: tuple[ApprovedRename, ...], unique: frozenset[ApprovedRename],
) -> bool:
    target = repo / path
    if not pairs or target.is_symlink() or not target.is_file():
        return False
    texts = head_and_worktree(repo, path, target)
    if isinstance(texts, UnreadableText):
        return False
    before, after = texts
    if target.suffix == ".md":
        return before != after and approved_word_swaps(before, after, pairs, unique)
    return target.suffix == ".rs" and approved_reference_tokens(before, after, pairs, unique)


def rename_pair_text(pair: ApprovedRename) -> str:
    parent = "::".join((*pair.qualifier, pair.parent))
    return f"`{parent}::{pair.old}` -> `{parent}::{pair.new}`"


@dataclass(frozen=True)
class NoCrateRoot:
    """No folder above the module file holds a `lib.rs` or `main.rs`."""


@dataclass(frozen=True)
class Library:
    """The library target of the renamed file's crate, by the name that paths in other crates start with."""

    name: str


@dataclass(frozen=True)
class NoLibrary:
    """The renamed file's crate has no library target the gate can name, so no path outside the crate names its modules."""


@dataclass(frozen=True)
class PathAttributes:
    """The `mod` keywords whose attributes hold a `path` word, the ones whose file the scan reads with certainty, and the
    string of each one whose path is the module file."""

    keywords: frozenset[int]
    resolved: frozenset[int]
    literals: Mapping[int, int]

    @property
    def uncertain(self) -> frozenset[int]:
        """The `mod` keywords whose `path` word names a file the scan cannot read with certainty."""
        return self.keywords - self.resolved


@dataclass(frozen=True)
class UncertainModulePath:
    """The file has a `path` word whose file the scan cannot read with certainty, so it may declare a renamed module in
    a form the rename gate cannot rename."""


@dataclass(frozen=True)
class ModuleBinding:
    """An item, import or alias that binds the renamed module's name in one inline module scope of a file."""

    scope: tuple[InlineModule, ...]
    renamed: bool


@dataclass(frozen=True)
class GlobImport:
    """A `*` import in one inline module scope, and the module path it imports from."""

    scope: tuple[InlineModule, ...]
    source: tuple[str, ...] | style_footprint.UnresolvedPath


# The item keywords whose name is in the type namespace, where a module name lives.
TYPE_ITEM_KEYWORDS = frozenset({"mod", "struct", "enum", "union", "trait", "type"})
# The words after a `use` leaf.
USE_LEAF_ENDS = frozenset({";", ",", "}", "as"})
# A path in a comment that starts at `crate`, as in an intra-doc link `[`crate::ledger::lock`]`.
CRATE_PATH = re.compile(r"(?<![\w:$])crate(?:::[A-Za-z_][A-Za-z0-9_]*)+")
# A `path` word, then `=` and a string the scan cannot read with certainty: a raw string, or a string with an escape,
# with whitespace or comments between them. Such a string can name any module file without its name as a word.
UNREAD_PATH_STRING = re.compile(r'(?<![\w])path(?:\s|/\*.*?\*/|//[^\n]*)*=(?:\s|/\*.*?\*/|//[^\n]*)*(?:r#*"|"[^"\\]*\\)',
                                re.DOTALL)


@dataclass(frozen=True)
class UncachedCrateRoots:
    """The caller has no refill cache for working tree folders."""


_UNCACHED_CRATE_ROOTS = UncachedCrateRoots()


def crate_root(repo: Path, file: str, *,
               folders: dict[PurePosixPath, bool] | UncachedCrateRoots = _UNCACHED_CRATE_ROOTS) -> PurePosixPath | NoCrateRoot:
    """The nearest folder above the module file that holds a crate root file."""
    checked: dict[PurePosixPath, bool] = {} if isinstance(folders, UncachedCrateRoots) else folders
    for folder in PurePosixPath(file).parents:
        if folder not in checked:
            checked[folder] = any((repo / folder / name).is_file() for name in ("lib.rs", "main.rs"))
        if checked[folder]:
            return folder
    return NoCrateRoot()


def crate_library(repo: Path, root: PurePosixPath) -> Library | NoLibrary:
    """The library of the crate whose root files are in root: its `[lib]` name, else its package name in snake case."""
    manifest = repo / root.parent / "Cargo.toml"
    if not (repo / root / "lib.rs").is_file() or not manifest.is_file():
        return NoLibrary()
    try:
        data: dict[str, object] = tomllib.loads(manifest.read_text())
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        return NoLibrary()
    for table in (data.get("lib"), data.get("package")):
        if isinstance(table, dict) and isinstance(name := cast(dict[str, object], table).get("name"), str):
            return Library(name.replace("-", "_"))
    return NoLibrary()


@dataclass(frozen=True)
class DeclarationScan:
    """One Rust file at path read at a commit as its `plain_words`, and the module file whose `mod` declarations the
    scan finds in it."""

    path: str
    words: tuple[str, ...]
    module: style_footprint.CrateModule
    parent: tuple[str, ...]
    file: str

    def declares(self) -> bool:
        """Whether a `mod` item of the file declares the module file, or can: a `mod <name>;` line that resolves to it,
        a `#[path]` string that names it, or a `path` word whose file the scan cannot read with certainty (a `path`
        attribute in an inline module, a `cfg_attr` that holds `path`, or a `path` on an inline module, which mounts a
        folder for the modules in it)."""
        starts = style_footprint.code_item_starts(self.words)
        modules = inline_modules(self.words, starts)
        paths = self.path_attributes(starts, modules)
        name = module_name(self.file)
        return bool(paths.literals or paths.uncertain) or any(
            word == name and self.mod_line(index, starts, modules, paths) for index, word in enumerate(self.words))

    def scope_module(self, scope: tuple[InlineModule, ...]) -> style_footprint.CrateModule:
        if isinstance(self.module, style_footprint.OutsideCrate):
            return self.module
        return self.module + tuple(module.name for module in scope)

    def mod_line(self, index: int, starts: frozenset[int], modules: tuple[InlineModule, ...], paths: PathAttributes) -> bool:
        """Whether the word at index is the name in the module file's `mod <name>;` line.

        A line with a `path` attribute declares the module only when the attribute's string names its file.
        """
        if not (self.words[index - 1:index] == ("mod",) and index - 1 in starts
                and self.words[index + 1:index + 2] == (";",)):
            return False
        if index - 1 in paths.keywords:
            return index - 1 in paths.literals
        return self.scope_module(enclosing(modules, index)) == self.parent

    def path_attributes(self, starts: frozenset[int], modules: tuple[InlineModule, ...]) -> PathAttributes:
        """The `path` attributes of the file's `mod` items.

        A `#[path = "<string>"]` names the module file when it is the only `path` word of a `mod` at an item start
        outside every inline module, and its string, read from the file's own folder, is the module file and ends with
        its name. A string with an escape, or a `path` word in any other form, names no file the gate can read. The
        scan reads the file of a `mod <name>;` with a `path` attribute in that form with certainty.
        """
        words, name = self.words, PurePosixPath(self.file).name
        spans = dict(style_footprint.attribute_spans(words))
        attributes = style_footprint.decorated_items(words)
        keywords = frozenset(owner for owner, words_of in attributes.items() if words[owner] == "mod" and "path" in words_of)
        resolved: set[int] = set()
        literals: dict[int, int] = {}
        for start, owner in style_footprint.attribute_owners(words).items():
            named = words[start + 4][1:-1] if spans[start] == start + 6 else ""
            readable = (owner in keywords and owner in starts and attributes[owner].count("path") == 1
                        and not enclosing(modules, owner)
                        and words[start + 1:start + 5] == ("[", "path", "=", f'"{named}"') and "\\" not in named)
            if readable and words[owner + 2:owner + 3] == (";",):
                resolved.add(owner)
            if (readable and named.rsplit("/", 1)[-1] == name
                    and posixpath.normpath(str(PurePosixPath(self.path).parent / named)) == self.file):
                literals[owner] = start + 4
        return PathAttributes(keywords, frozenset(resolved), MappingProxyType(literals))


@dataclass(frozen=True)
class RenamedModuleScan(DeclarationScan):
    """A declaration scan of a module file rename's old file that also finds the module's references in it."""

    new: str
    library: Library | NoLibrary

    @property
    def moved(self) -> FileRename:
        return FileRename(self.file, self.new)

    def renames(self) -> Mapping[int, str] | UncertainModulePath:
        """The words that name the renamed module, each with its new word: its `mod` line, the path segments that name
        it, and the `#[path]` string that names its file.

        A word is a site only when the scan is certain; the gate keeps every other word unchanged. A file with a `path`
        word whose file the scan cannot read with certainty (`PathAttributes.uncertain`) has no sites the gate can prove.
        """
        words, stem = self.words, self.moved.old_stem
        starts = style_footprint.code_item_starts(words)
        modules = inline_modules(words, starts)
        paths = self.path_attributes(starts, modules)
        if paths.uncertain:
            return UncertainModulePath()
        trees = style_footprint.use_trees(words, starts)
        depths = (0, *accumulate((word == "{") - (word == "}") for word in words))
        bindings: list[ModuleBinding] = []
        globs: list[GlobImport] = []
        block_bindings = False
        for index, word in enumerate(words[:-1]):
            if index == 0 or word not in {"*", stem}:
                continue
            # A binding is in the scope of its `use` keyword, or of the keyword just before its name.
            anchor = trees.keywords.get(index, index - 1)
            scope = enclosing(modules, anchor)
            if word == "*":
                if index in trees.prefixes:
                    globs.append(GlobImport(scope, style_footprint.resolved_module(trees.prefixes[index],
                                                                                   self.scope_module(scope))))
                continue
            renamed = self.mod_line(index, starts, modules, paths)
            if index in trees.prefixes and words[index + 1] in {";", ",", "}"}:
                renamed = self.names_parent(trees.prefixes[index], self.scope_module(scope))
            elif not (renamed or words[index - 1] == "as"
                      or (words[index - 1] in TYPE_ITEM_KEYWORDS and index - 1 in starts)
                      or words[index - 2:index] == ("extern", "crate")):
                continue
            if depths[anchor] == len(scope):
                bindings.append(ModuleBinding(scope, renamed))
            else:
                block_bindings = True
        found: set[int] = set()
        for index, word in enumerate(words[:-1]):
            if index == 0 or word != stem or words[index - 1] == "." or words[index + 1:index + 3] == ("::", "<"):
                continue
            scope = enclosing(modules, index)
            if self.mod_line(index, starts, modules, paths):
                found.add(index)
            elif index in trees.prefixes and (trees.prefixes[index] or words[index - 1] == "::"):
                if (words[index + 1] == "::" or words[index + 1] in USE_LEAF_ENDS) and self.names_parent(
                        trees.prefixes[index], self.scope_module(enclosing(modules, trees.keywords[index]))):
                    found.add(index)
            elif words[index + 1] == "::":
                prefix = self.qualifier(index)
                if ((prefix and self.names_parent(prefix, self.scope_module(scope)))
                        or (not prefix and words[index - 1] != "::" and not block_bindings
                            and self.bound_in(scope, tuple(bindings), tuple(globs)))):
                    found.add(index)
        old_name, new_name = PurePosixPath(self.moved.old).name, PurePosixPath(self.moved.new).name
        return ({index: self.moved.new_stem for index in found}
                | {index: words[index].removesuffix(old_name + '"') + new_name + '"' for index in paths.literals.values()})

    def names_parent(self, prefix: tuple[str, ...], module: style_footprint.CrateModule) -> bool:
        """Whether a path prefix read in module names the renamed module's parent.

        A plain prefix such as `ledger` names it from a child of module inside the crate, and from the library's name in
        a file outside the crate.
        """
        if prefix and prefix[0] in style_footprint.PATH_ANCHORS:
            return style_footprint.resolved_module(prefix, module) == self.parent
        if not prefix or style_footprint.PATH_ANCHORS & set(prefix):
            return False
        if isinstance(module, style_footprint.OutsideCrate):
            return isinstance(self.library, Library) and prefix == (self.library.name, *self.parent)
        return module + prefix == self.parent

    def qualifier(self, index: int) -> tuple[str, ...]:
        """The path segments joined by `::` before the word at index."""
        segments: list[str] = []
        while index >= 2 and self.words[index - 1] == "::" and style_footprint.IDENTIFIER.fullmatch(self.words[index - 2]):
            segments.insert(0, self.words[index - 2])
            index -= 2
        return () if index >= 1 and self.words[index - 1] == "::" else tuple(segments)

    def bound_in(self, scope: tuple[InlineModule, ...], bindings: tuple[ModuleBinding, ...],
                 globs: tuple[GlobImport, ...]) -> bool:
        """Whether the stem names the renamed module in scope: every binding there does, or with none, a glob brings it.

        A glob from an outer inline module scope of the file brings what that scope binds.
        """
        bound = tuple(binding.renamed for binding in bindings if binding.scope == scope)
        if bound:
            return all(bound)
        for glob in globs:
            if glob.scope != scope:
                continue
            if glob.source == self.parent or any(
                    glob.source == self.scope_module(scope[:depth]) and self.bound_in(scope[:depth], bindings, globs)
                    for depth in range(len(scope))):
                return True
        return False


def renamed_comment(line: str, scans: tuple[RenamedModuleScan, ...]) -> str:
    """The comment line with each `crate` path segment that names a renamed module changed to the module's new name.

    A segment names a renamed module when it is the old name and the segments before it name the module's parent. A
    comment has no certain scope, so a `self` or `super` path stays unchanged.
    """
    def renamed_path(path: re.Match[str]) -> str:
        segments = path[0].split("::")
        return "::".join(next((scan.moved.new_stem for scan in scans if segment == scan.moved.old_stem
                               and scan.names_parent(tuple(segments[:index]), scan.module)), segment)
                         for index, segment in enumerate(segments))
    return CRATE_PATH.sub(renamed_path, line)


@dataclass(frozen=True)
class RenamedText:
    """A Rust file's HEAD code and comment lines with the edits of the approved renames made, in canonical order.

    Module sites tells whether the file names a module of an approved file rename, in its code or in a comment.
    """

    code: tuple[style_footprint.CodePiece, ...]
    module_sites: bool

    def matches(self, after: str) -> bool:
        """Whether the worktree text has this code and these comment lines in canonical order."""
        try:
            spans = style_footprint.token_spans(after)
        except style_footprint.UnreadableTokenSpans:
            return False
        return (len(spans) == len(style_footprint.tokens(after))
                and self.code == style_footprint.canonical_code(
                    tuple(span.token.value for span in spans),
                    style_footprint.comment_gaps(after, spans, lambda line: line)))


@dataclass(frozen=True)
class NoRenamedText:
    """The HEAD text has a token the gate cannot read, or a renamed file is not in a crate whose modules it can name."""


def plain_words(spans: tuple[style_footprint.TokenSpan, ...]) -> tuple[str, ...]:
    """The words of the spans with each raw identifier read as its plain word, so `#[r#path = ...]` and `mod r#name;`
    read as `path` and `name`."""
    return tuple(span.token.value.removeprefix("r#") if span.token.kind == "identifier" else span.token.value
                 for span in spans)


@dataclass(frozen=True)
class ModuleSiteReading:
    """Whether a Rust file names a module of an approved file rename, in its code or in a comment."""

    module_sites: bool


@dataclass(frozen=True)
class _ModuleRenames:
    """A Rust file's HEAD words and comment lines with the module sites of the approved file renames renamed."""

    words: tuple[str, ...]
    renamed: tuple[str, ...]
    comments: tuple[tuple[str, ...], ...]
    module_sites: bool


def _head_spans(before: str) -> tuple[style_footprint.TokenSpan, ...] | NoRenamedText:
    """The token spans of a HEAD text, or `NoRenamedText` when the text has a token the gate cannot read."""
    try:
        old = style_footprint.token_spans(before)
    except style_footprint.UnreadableTokenSpans:
        return NoRenamedText()
    return old if len(old) == len(style_footprint.tokens(before)) else NoRenamedText()


def _module_renames(repo: Path, path: str, before: str, old: tuple[style_footprint.TokenSpan, ...],
                    moves: tuple[FileRename, ...], *,
                    folders: dict[PurePosixPath, bool] | UncachedCrateRoots = _UNCACHED_CRATE_ROOTS
                    ) -> _ModuleRenames | NoRenamedText | UncertainModulePath:
    """Rename each module site of an approved file rename in the HEAD text of the Rust file at path, from its spans old.

    The scan reads the file's `plain_words`, and a raw site keeps its `r#`, so `mod r#lock;` takes
    `mod r#mutation_lock;`. In comments, each `crate` path to a renamed module is renamed.
    """
    plain = plain_words(old)

    def scans() -> Generator[RenamedModuleScan | NoRenamedText]:
        for moved in moves:
            root = crate_root(repo, moved.old, folders=folders)
            if isinstance(root, NoCrateRoot):
                yield NoRenamedText()
                return
            module = style_footprint.crate_module(moved.old, root)
            if isinstance(module, style_footprint.OutsideCrate):
                yield NoRenamedText()
                return
            yield RenamedModuleScan(path, plain, style_footprint.crate_module(path, root), module[:-1], moved.old,
                                    moved.new, crate_library(repo, root))

    return module_renames_from_scans(path, before, old, scans())


def module_renames_from_scans(path: str, before: str, old: tuple[style_footprint.TokenSpan, ...],
                              scans: Iterable[RenamedModuleScan | NoRenamedText]) -> _ModuleRenames | NoRenamedText | UncertainModulePath:
    """Apply the scans to the code and comments of the file at path."""
    words, plain = tuple(span.token.value for span in old), plain_words(old)
    renamed = list(words)
    applied: list[RenamedModuleScan] = []
    for scan in scans:
        if isinstance(scan, NoRenamedText):
            return scan
        if scan.path != path:
            raise ValueError("the module scan belongs to a different file")
        sites = scan.renames()
        if isinstance(sites, UncertainModulePath):
            return sites
        for index, word in sites.items():
            renamed[index] = words[index].removesuffix(plain[index]) + word
        applied.append(scan)
    comment_scans = tuple(applied)
    comments = style_footprint.comment_gaps(before, old, lambda line: renamed_comment(line, comment_scans))
    module_sites = tuple(renamed) != words or comments != style_footprint.comment_gaps(before, old, lambda line: line)
    return _ModuleRenames(words, tuple(renamed), comments, module_sites)


def module_site_readings(repo: Path, path: str, before: str, moves: tuple[FileRename, ...], *,
                         folders: dict[PurePosixPath, bool] | UncachedCrateRoots = _UNCACHED_CRATE_ROOTS
                         ) -> tuple[ModuleSiteReading | NoRenamedText | UncertainModulePath, ...]:
    """Whether the Rust file at path names a module of each move, without the renamed code that `renamed_text` builds.

    One token read of the file serves every move.
    """
    old = _head_spans(before)
    if isinstance(old, NoRenamedText):
        return tuple(old for _ in moves)
    readings: list[ModuleSiteReading | NoRenamedText | UncertainModulePath] = []
    for moved in moves:
        renames = _module_renames(repo, path, before, old, (moved,), folders=folders)
        readings.append(ModuleSiteReading(renames.module_sites) if isinstance(renames, _ModuleRenames) else renames)
    return tuple(readings)


def renamed_text(repo: Path, path: str, before: str, moves: tuple[FileRename, ...],
                 pairs: tuple[ApprovedRename, ...], *,
                 declarations: tuple[ApprovedRename, ...] = ()) -> RenamedText | NoRenamedText | UncertainModulePath:
    """Apply approved edits to module sites, declarations, and qualified references in the HEAD text."""
    old = _head_spans(before)
    if isinstance(old, NoRenamedText):
        return old
    renames = _module_renames(repo, path, before, old, moves)
    if not isinstance(renames, _ModuleRenames):
        return renames
    words, renamed = renames.words, list(renames.renamed)
    for pair in declarations:
        sites = declaration_sites(words, path, pair, pair.old)
        if isinstance(sites, Declarations):
            for index in sites.sites:
                renamed[index] = pair.new
    use_parents = use_reference_parents(words)
    for index, word in enumerate(words):
        for pair in pairs:
            if word == pair.old and approved_reference_qualifier(words, index, use_parents, pair):
                renamed[index] = pair.new
    return RenamedText(style_footprint.canonical_code(tuple(renamed), renames.comments), renames.module_sites)


def module_declaration_text(text: str) -> ModuleDeclarations | UnreadableDeclarationText:
    """Scan source and keep only its module declarations."""
    try:
        spans = style_footprint.token_spans(text)
    except style_footprint.UnreadableTokenSpans:
        return UnreadableDeclarationText()
    if len(spans) != len(style_footprint.tokens(text)):
        return UnreadableDeclarationText()
    words = plain_words(spans)
    starts = style_footprint.code_item_starts(words)
    modules = inline_modules(words, starts)
    attributes = style_footprint.decorated_items(words)
    paths: dict[int, LiteralModulePath | UncertainDeclarationPath] = {
        owner: UncertainDeclarationPath() for owner, decorated in attributes.items()
        if words[owner] == "mod" and "path" in decorated}
    attribute_spans = dict(style_footprint.attribute_spans(words))
    for start, owner in style_footprint.attribute_owners(words).items():
        named = words[start + 4][1:-1] if attribute_spans[start] == start + 6 else ""
        if (owner in paths and owner in starts and attributes[owner].count("path") == 1
                and words[start + 1:start + 5] == ("[", "path", "=", f'"{named}"') and "\\" not in named
                and words[owner + 2:owner + 3] == (";",)):
            paths[owner] = LiteralModulePath(named)
    declarations = tuple(ModuleDeclaration(next(iter(words[owner + 1:owner + 2]), ""),
                                           tuple(module.name for module in enclosing(modules, owner)),
                                           paths.get(owner, DefaultModulePath()))
                         for owner in sorted(paths.keys() | {index for index, word in enumerate(words)
                                                              if word == "mod" and index in starts
                                                              and words[index + 2:index + 3] == (";",)}))
    return ModuleDeclarations(declarations)


def reader_module_declaration_text(facts: style_reader.BlobFacts) -> ModuleDeclarations | UnreadableDeclarationText:
    """Restore module declarations directly from the reader's module scan."""
    reading = facts.module_scan()
    if isinstance(reading, style_reader.UnreadableFact):
        return UnreadableDeclarationText()
    declarations: list[ModuleDeclaration] = []
    for row in reading.declarations:
        location: DefaultModulePath | LiteralModulePath | UncertainDeclarationPath
        if isinstance(row.path, str):
            location = LiteralModulePath(row.path)
        elif row.path == style_reader.ModulePathForm.DEFAULT:
            location = DefaultModulePath()
        else:
            location = UncertainDeclarationPath()
        declarations.append(ModuleDeclaration(row.name, row.scope, location))
    return ModuleDeclarations(tuple(declarations))


def declares_module(repo: Path, path: str, text: str | ModuleDeclarations | UnreadableDeclarationText, file: str, *,
                     folders: dict[PurePosixPath, bool] | UncachedCrateRoots = _UNCACHED_CRATE_ROOTS) -> bool:
    """Read kept declaration syntax, or scan text supplied directly by a caller."""
    reading = module_declaration_text(text) if isinstance(text, str) else text
    root = crate_root(repo, file, folders=folders)
    if isinstance(reading, UnreadableDeclarationText) or isinstance(root, NoCrateRoot):
        return True
    module = style_footprint.crate_module(file, root)
    if isinstance(module, style_footprint.OutsideCrate):
        return True
    return reading.declares(path, style_footprint.crate_module(path, root), module[:-1], file)


def approved_module_file(repo: Path, path: str, moves: tuple[FileRename, ...], pairs: tuple[ApprovedRename, ...]) -> bool:
    """Whether a Rust file outside the findings changes only the `mod` lines, `#[path]` strings and module paths of
    approved file renames, and the qualified references of approved renames.

    The file must name a renamed module, and its worktree text must be its renamed_text. A file that names no renamed
    module is judged by approved_reference_file alone, and a file with a `path` attribute the scan cannot read with
    certainty (`UncertainModulePath`) is not approved.
    """
    target = repo / path
    if not moves or target.suffix != ".rs" or target.is_symlink() or not target.is_file():
        return False
    texts = head_and_worktree(repo, path, target)
    if isinstance(texts, UnreadableText):
        return False
    expected = renamed_text(repo, path, texts[0], moves, pairs)
    return isinstance(expected, RenamedText) and expected.module_sites and expected.matches(texts[1])


def approved_renamed_file(repo: Path, moved: FileRename, moves: tuple[FileRename, ...],
                          pairs: tuple[ApprovedRename, ...], *, declarations: tuple[ApprovedRename, ...] = ()) -> bool:
    """Whether the new file of an approved file rename is the old file at HEAD with only the edits approved_module_file
    allows, so no definition moves into or out of it.

    The old file must be gone and no file may be at the new path in HEAD. Self references such as `crate::ledger::lock`
    take the new name. The file's `use` and `mod` lines may take another order, which moves no definition between files.
    """
    target = repo / moved.new
    in_head = subprocess.run(["git", "-C", str(repo), "cat-file", "-e", f"HEAD:{moved.new}"],
                             capture_output=True, check=False).returncode == 0
    if target.is_symlink() or not target.is_file() or os.path.lexists(repo / moved.old) or in_head:
        return False
    texts = head_and_worktree(repo, moved.old, target)
    if isinstance(texts, UnreadableText):
        return False
    # An unchanged file needs no scan, so a file outside every crate root, as in `tests/`, can move too.
    if texts[0] == texts[1]:
        return True
    expected = renamed_text(repo, moved.old, texts[0], moves, pairs, declarations=declarations)
    return isinstance(expected, RenamedText) and expected.matches(texts[1])


def outside_refusal(path: str, moves: tuple[FileRename, ...]) -> str:
    """Why the gate refuses a changed file outside the findings: a person moves a renamed module's folder of children."""
    for moved in moves:
        for folder in moved.module_folders:
            if path.startswith(folder + "/"):
                return f"{path} (in {folder}/, the folder of a renamed module: a person moves it)"
    return f"{path} (change is not an approved rename reference)"


def worktree_file(repo: Path, path: str) -> bytes | Folder | MissingFile:
    target = repo / path
    if target.is_dir():
        return Folder()
    return target.read_bytes() if target.is_file() else MissingFile()


def worktree_check(repo: Path, finding: style_ledger.HeldFinding, moves: Mapping[str, str]) -> AppliedCheck:
    """Whether the finding's change is in the worktree."""
    pair = approved_rename(finding.kind, finding.before, finding.after)
    paths: Mapping[str, str] = moves if isinstance(pair, ApprovedRename) else {}
    return applied_check(finding.kind, finding.before, finding.after, finding.path,
                         lambda path: worktree_file(repo, paths.get(path, path)))


def remaining_inline_module_reference(repo: Path, name: str) -> str | None:
    """Return a Rust file that still uses the old identifier."""
    result = subprocess.run(["git", "-C", str(repo), "grep", "--untracked", "-F", "-l", "-z", "-w",
                             "-e", name, "--", "*.rs"], capture_output=True, text=True, check=False)
    if result.returncode not in {0, 1}:
        raise style_ledger.CheckCouldNotRun(f"cannot check references to {name}: {result.stderr.strip()}")
    for path in filter(None, result.stdout.split("\0")):
        source = worktree_file(repo, path)
        if not isinstance(source, bytes):
            raise style_ledger.CheckCouldNotRun(f"cannot read {path} to check references to {name}")
        if any(token.kind == "identifier" and token.value.removeprefix("r#") == name
               for token in style_footprint.tokens(source.decode(errors="replace"))):
            return path
    return None


def binding_pairs(findings: tuple[style_ledger.HeldFinding, ...]) -> Mapping[str, tuple[BindingRename, ...]]:
    """The approved local name pairs grouped by their original file."""
    paths: dict[str, list[BindingRename]] = defaultdict(list)
    for finding in findings:
        rename = binding_rename(finding.kind, finding.before, finding.after, finding.line, finding.text)
        if isinstance(rename, BindingRename):
            paths[finding.path].append(rename)
    return {path: tuple(renames) for path, renames in paths.items()}


def binding_worktree_checks(repo: Path, renames: Mapping[str, tuple[BindingRename, ...]],
                            base: str) -> Mapping[str, Mapping[BindingRename, AppliedCheck]]:
    """Check each file once, from the ticket's saved base (or HEAD before its base is saved)."""
    if not renames:
        return {}
    original = style_footprint.RevisionTree(repo, base or "HEAD")
    checks: dict[str, Mapping[BindingRename, AppliedCheck]] = {}
    for path, pairs in renames.items():
        edited = worktree_file(repo, path)
        if path not in original.paths or not isinstance(edited, bytes):
            unchecked = BindingProof({pair: NoAppliedCheck("rename") for pair in pairs}, {}, False, {})
            before = original.text(path) if path in original.paths else ""
            checks[path] = binding_admission_check(before, pairs, unchecked, current=edited.decode(errors="replace") if isinstance(edited, bytes) else "").checks
            continue
        before = original.text(path)
        proof = binding_rename_check(path, before, edited.decode(errors="replace"), pairs)
        checks[path] = binding_admission_check(before, pairs, proof, current=edited.decode(errors="replace")).checks
    return checks


@dataclass(frozen=True)
class ApprovedTicket:
    """The findings of a proposal ticket whose decision is approved, their approved file renames, and the paths that
    the findings and renames allow."""

    findings: tuple[style_ledger.HeldFinding, ...]
    moves: tuple[FileRename, ...]
    allowed: frozenset[str]


def decision_approves(decision: Issue, selected_rules: frozenset[str], crate: str) -> bool:
    """The gate's one approval check, shared by proposal builds and approved sites in coverage tickets."""
    return (decision.value("status") == "open" and style_proposals.is_decision(decision)
            and isinstance(decision_answer(decision), ApprovedDecision)
            and selected_rules == frozenset({decision.value("style_rule")}) and decision.value("style_crate") == crate)


def approved_ticket(
    ledger: style_ledger.Ledger, ticket_id: str, origin: style_ledger.ApprovedProposal,
) -> ApprovedTicket:
    """Require open approval for each selected rule and the ticket's crate and filed findings.

    Approval follows the findings when refill lends the work to another unit. The gate and `widen` both read it here.
    """
    if not origin.finding_ids:
        raise style_ledger.LedgerError("proposal ticket " + made_before_decisions(ticket_id))
    by_id = {finding.finding_id: finding for issue in origin.issues for finding in ledger.proposal_findings(issue)}
    if any(identity not in by_id for identity in origin.finding_ids):
        raise style_ledger.LedgerError("proposal ticket findings changed")
    findings = tuple(by_id[identity] for identity in origin.finding_ids)
    if any(not isinstance(finding.state, style_ledger.Filed) or finding.state.proposal not in origin.issues
           or finding.build_ticket != style_ledger.BuildTicket(ticket_id) for finding in findings):
        raise style_ledger.LedgerError("proposal approval or filed findings changed")
    crate = ledger.ticket_crate(ticket_id)
    for issue in origin.issues:
        decision = Issue(issue, frontmatter(issue))
        selected_rules = frozenset(style_ledger.base_rule(finding.rule) for finding in findings
                                   if isinstance(finding.state, style_ledger.Filed) and finding.state.proposal == issue)
        if not decision_approves(decision, selected_rules, crate):
            raise style_ledger.LedgerError("proposal approval or filed findings changed")
    ticket = ledger.ticket_get(ticket_id)
    reservation = ledger.reservation_plan(ticket, origin.base, frozenset())
    if isinstance(reservation, style_ledger.RefusedReservation):
        raise style_ledger.LedgerError(reservation.reason)
    return ApprovedTicket(findings, reservation.moves, reservation.editable_paths)


def widen(repo: Path, ticket_id: str, paths: tuple[str, ...], reason: str, by: str, *, session_dir: str = "") -> None:
    """Allow paths outside the findings of an approved proposal ticket, and print the ticket's widened paths."""
    with style_ledger.open_ledger(repo) as ledger:

        def allowed() -> frozenset[str]:
            origin = ledger.ticket_origin(ticket_id)
            if isinstance(origin, style_ledger.SelectedByCoverage):
                raise style_ledger.LedgerError(f"{ticket_id}: only a proposal ticket widens")
            return approved_ticket(ledger, ticket_id, origin).allowed

        widened = ledger.ticket_widen(ticket_id, paths, reason, by, allowed)
        run = session_dir or os.environ.get("UNIT_RUN_DIR", "")
        if run:
            widen_live_dispatch(Path(run), ticket_id, tuple(entry["path"] for entry in widened))
        for entry in widened:
            print(style_ledger.widened_line(entry))


def widen_live_dispatch(run: Path, ticket_id: str, widened: tuple[str, ...]) -> None:
    """Add the widened paths to the active ticket's path list and dispatch manifest."""
    from scripts.direct import phase_reservation
    from scripts.lib import unit_runs

    record = run / unit_runs.STATE_FILE
    if not record.is_file():
        return
    state = cast(dict[str, object], json.loads(record.read_text()))
    passes = cast(dict[str, dict[str, object]], state.get("pass", {}))
    slot = f"style-ticket-{ticket_id}"
    active = passes.get(slot, {})
    if active.get("status") != "active":
        return
    phase = cast(dict[str, str], active["phase"])
    directory = phase_reservation.phase_directory(run, phase["id"])
    with (directory / "ticket-paths.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        manifests = sorted(directory.glob("dispatch_[0-9]*_paths.json"),
                           key=lambda path: int(path.name.split("_")[1]), reverse=True)
        for manifest_path in manifests:
            manifest = cast(dict[str, object], json.loads(manifest_path.read_text()))
            if manifest.get("worker") == slot:
                break
        else:
            raise style_ledger.LedgerError(f"{ticket_id}: active dispatch has no path manifest; rerun widen")
        paths_file = directory / "ticket-paths.txt"
        previous = paths_file.read_text() if paths_file.exists() else ""
        dispatched = cast(list[str], manifest["paths"])
        updated = list(dict.fromkeys((*dispatched, *widened)))
        if updated != dispatched:
            manifest["paths"] = updated
            atomic_write(manifest_path, json.dumps(manifest).encode())
        current = "\n".join(updated) + "\n"
        if current != previous:
            atomic_write(paths_file, current.encode())


def run_verification_step(repo: Path, stage: str, package: str) -> subprocess.CompletedProcess[bytes]:
    """Run one verify.sh stage for the package, or for the workspace when the package is ""."""
    from scripts.copies import copies

    return subprocess.run(["bash", str(Path.home() / ".claude/scripts/direct/verify.sh"), stage, *([package] if package else [])],
                          cwd=repo, check=False, pass_fds=copies.COMMAND_LOCKS.get())


@dataclass(frozen=True)
class TicketSourceView:
    repo: Path
    commit: str
    isolated: bool


def ticket_paths(ledger: style_ledger.Ledger, ticket: style_ledger.TicketRecord, repo: Path) -> tuple[str, ...]:
    """Read the reservation paths for snapshots and worker dispatch."""
    base = git(repo, "rev-parse", "HEAD").strip() if ticket["state"] == "queued" and not ticket["base"] else ""
    return tuple(sorted(ledger.open_ticket_reservation(ticket, base=base).paths))


def ticket_snapshot(ledger: style_ledger.Ledger, ticket: style_ledger.TicketRecord, repo: Path) -> str:
    """Capture only the ticket's conservative edit paths."""
    return style_footprint.worktree_commit(repo, style_footprint.TicketSourcePaths(ticket_paths(ledger, ticket, repo)))


def isolated_ticket_source(ledger: style_ledger.Ledger, ticket: style_ledger.TicketRecord) -> bool:
    assigned = sum(item["state"] == "assigned" for item in ledger.ticket_open(ticket["unit"]))
    config = style_config.config_for_unit(ticket["unit"], ledger.staff_resolver().record)
    return assigned > 1 or config.assignment(ledger.unit_name(ticket["unit"])).open_tickets > 1


@contextmanager
def candidate_source(repo: Path, commit: str) -> Generator[TicketSourceView]:
    """Use the unit's reused copy with the candidate changes visible against its parent."""
    from scripts.copies import copies

    with publication_path(repo, "candidate.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with copies.standing(copies.source_owner(repo), repo, copies.CommittedSource(commit), step="style") as tree:
            _ = git(tree, "config", "user.name", "Style gate")
            _ = git(tree, "config", "user.email", "style-gate@example.invalid")
            parent = git(tree, "rev-parse", commit + "^").strip()
            _ = git(tree, "update-ref", "HEAD", parent, commit)
            yield TicketSourceView(tree, commit, True)


@contextmanager
def ticket_source(ledger: style_ledger.Ledger, repo: Path, ticket_id: str) -> Generator[TicketSourceView]:
    ticket = ledger.ticket_get(ticket_id)
    if isolated_ticket_source(ledger, ticket):
        commit = ticket_snapshot(ledger, ticket, repo)
        with candidate_source(repo, commit) as view:
            yield view
    else:
        yield TicketSourceView(repo, "HEAD", False)


def verify_ticket(repo: Path, ticket_id: str) -> int:
    """Run the existing verification stages against the selected source view."""
    with style_ledger.open_ledger(repo) as ledger, ticket_source(ledger, repo, ticket_id) as view:
        return verify_source(ledger, repo, ticket_id, view)


def verify_source(ledger: style_ledger.Ledger, repo: Path, ticket_id: str, view: TicketSourceView) -> int:
    ticket = ledger.ticket_get(ticket_id)
    if ticket["state"] != "assigned":
        raise style_ledger.LedgerError(f"{ticket_id}: verification requires an assigned ticket")
    snapshot = view.commit if view.isolated else style_footprint.worktree_commit(repo)
    tree = git(repo, "rev-parse", f"{snapshot}^{{tree}}").strip()
    sources = style_footprint.RevisionTree(ledger.repo, snapshot)
    changed = ledger.ticket_changed_paths(ticket, snapshot)
    crates = {ticket["crate"]} | {sources.crate(path) for path in changed
                                  if path.endswith((".rs", "Cargo.toml", "Cargo.lock"))}
    names = {verified_package(sources, crate) for crate in crates}
    packages = [""] if "" in names else sorted(names)
    for stage in ("check", "lint", "test"):
        for package in packages:
            status = run_verification_step(view.repo, stage, package).returncode
            if status:
                return status
            current = ticket_snapshot(ledger, ticket, repo) if view.isolated else style_footprint.worktree_commit(repo)
            if git(repo, "rev-parse", f"{current}^{{tree}}").strip() != tree:
                raise style_ledger.LedgerError(f"{ticket_id}: tree changed during {stage}")
    return 0


def verified_package(sources: style_footprint.RevisionTree, crate: str) -> str:
    """The crate's package name, or "" for a folder with no package: the workspace root."""
    manifest_path = str(PurePosixPath(crate) / "Cargo.toml")
    if manifest_path not in sources.paths:
        return ""
    manifest: dict[str, object] = tomllib.loads(sources.text(manifest_path))
    package_table = manifest.get("package")
    package = cast(dict[str, object], package_table).get("name", "") if isinstance(package_table, dict) else ""
    return package if isinstance(package, str) else ""


def update_ticket_index(repo: Path, publication: PendingPublication) -> None:
    """Update the index entries for the published paths."""
    paths = [":(literal)" + path for path in publication.paths]
    current = git(repo, "ls-files", "-z", "--", *paths).split("\0")
    entries = ["0 " + "0" * 40 + "\t" + path + "\0" for path in current if path]
    for entry in git(repo, "ls-tree", "-rz", publication.commit, "--", *paths).split("\0"):
        if entry:
            metadata, path = entry.split("\t", 1)
            mode, _, blob = metadata.split()
            entries.append(f"{mode} {blob}\t{path}\0")
    result = subprocess.run(["git", "-C", str(repo), "update-index", "-z", "--index-info"],
                            input="".join(entries), capture_output=True, text=True, check=False)
    if result.returncode:
        raise style_ledger.LedgerError(result.stderr.strip())


def complete_publication(repo: Path, ledger: style_ledger.Ledger, publication: PendingPublication) -> str:
    """Recover the publication before another publication can move HEAD."""
    from scripts.direct import phase_reservation

    head = git(repo, "rev-parse", "HEAD").strip()
    if head == publication.parent:
        _ = git(repo, "update-ref", publication.branch, publication.commit, publication.parent)
    elif head != publication.commit:
        raise style_ledger.LedgerError("publication recovery requires its parent or checkpoint at HEAD")
    update_ticket_index(repo, publication)
    directory = phase_reservation.phase_directory(Path(publication.session_dir), publication.phase)
    state = phase_reservation.read_state(directory)
    if state.get("kind") == phase_reservation.ACTIVE:
        phase_reservation.committed(directory, publication.commit, publication.ticket, repo)
    ledger.ticket_checkpoint(publication.ticket, publication.commit, publication.session_dir, publication.phase)
    if state.get("kind") in (phase_reservation.ACTIVE, phase_reservation.PENDING):
        _ = phase_reservation.release_held(directory, publication.ticket, publication.commit)
        if phase_reservation.read_state(directory).get("kind") in (phase_reservation.ACTIVE, phase_reservation.PENDING):
            raise style_ledger.LedgerError(f"{publication.ticket}: publication reservation is still held")
    _ = git(repo, "update-ref", "-d", "refs/style-publication/" + publication.branch.removeprefix("refs/heads/"))
    ledger.finish_publication(publication)
    return publication.commit


def recover_publication(repo: Path, ledger: style_ledger.Ledger) -> str:
    branch = git(repo, "rev-parse", "--symbolic-full-name", "HEAD").strip()
    publication = ledger.pending_publication(branch)
    if isinstance(publication, style_ledger.NoPendingPublication):
        return ""
    return complete_publication(repo, ledger, publication)


@contextmanager
def checkpoint_source(ledger: style_ledger.Ledger, repo: Path, ticket: style_ledger.TicketRecord,
                      snapshot: str) -> Generator[TicketSourceView]:
    if isolated_ticket_source(ledger, ticket):
        with candidate_source(repo, snapshot) as view:
            yield view
    else:
        yield TicketSourceView(repo, snapshot, False)


def publish_checkpoint(repo: Path, ticket_id: str, session_dir: Path, phase: str, message: str) -> str:
    """Publish the gated candidate and release its reservation before another publication."""
    repo = repo.resolve()
    with style_ledger.open_ledger(repo) as ledger:
        with publication_lock(repo):
            _ = recover_publication(repo, ledger)
            ticket = ledger.ticket_get(ticket_id)
            ledger.check_blocked_needs(ticket)
            checked_plan = ledger.open_ticket_reservation(ticket)
            if ticket["state"] == "checkpointed":
                return ticket["checkpoint"]
            ledger.check_ticket_pipeline(ticket_id)
            isolated = isolated_ticket_source(ledger, ticket)
            snapshot = ticket_snapshot(ledger, ticket, repo) if isolated else style_footprint.worktree_commit(repo)
            parent = git(repo, "rev-parse", "HEAD").strip()
        # Verification holds the reused copy, without holding the publication lock.
        with checkpoint_source(ledger, repo, ticket, snapshot) as view:
            status = gate_source(ledger, view.repo, ticket_id, parent if view.isolated else "")
            if not status:
                status = verify_source(ledger, repo, ticket_id, view)
            if not status:
                if view.isolated:
                    status = run_verification_step(view.repo, "doc", "").returncode
                else:
                    _ = git(repo, "read-tree", snapshot)
                    status = run_verification_step(repo, "doc", "").returncode
            if status:
                raise style_ledger.LedgerError(f"{ticket_id}: checkpoint gate exited {status}")
        with publication_lock(repo):
            _ = recover_publication(repo, ledger)
            current = ticket_snapshot(ledger, ticket, repo) if isolated else style_footprint.worktree_commit(repo)
            if (git(repo, "rev-parse", "HEAD").strip() != parent
                    or git(repo, "rev-parse", current + "^{tree}").strip()
                    != git(repo, "rev-parse", snapshot + "^{tree}").strip()):
                raise style_ledger.LedgerError("ticket source changed during verification; repeat checkpoint")
            tree = git(repo, "rev-parse", snapshot + "^{tree}").strip()
            made = subprocess.run(["git", "-C", str(repo), "commit-tree", tree, "-p", parent],
                                  input=message, text=True, capture_output=True, check=False)
            if made.returncode:
                raise style_ledger.LedgerError(made.stderr.strip())
            commit = made.stdout.strip()
            paths = (ledger.pipeline_footprint(ticket, frozenset({parent, snapshot})) if isolated else
                     frozenset(path for path in git(repo, "diff", "--no-renames", "--name-only", "-z", parent, snapshot).split("\0") if path))
            publication = PendingPublication(ticket_id, git(repo, "symbolic-ref", "HEAD").strip(), parent,
                                             commit, tuple(sorted(paths)), str(session_dir.resolve()), phase)
            ref = "refs/style-publication/" + publication.branch.removeprefix("refs/heads/")
            _ = git(repo, "update-ref", ref, commit)
            try:
                ledger.prepare_publication(ticket_id, publication, ticket, checked_plan)
            except (OSError, sqlite3.Error, ValueError):
                _ = git(repo, "update-ref", "-d", ref, commit)
                raise
            return complete_publication(repo, ledger, publication)


def approved_documentation_sites(ledger: style_ledger.Ledger, ticket_id: str,
                                 base: str) -> tuple[style_footprint.ApprovedDocumentationSite, ...]:
    """Pass existing decision approval to check 6 only at unchanged, ticket-owned source coordinates."""
    cells = ledger.latest_ticket_judgments(ticket_id)
    decisions: dict[Path, Issue] = {}
    trees: dict[str, style_footprint.RevisionTree] = {}
    sites: list[style_footprint.ApprovedDocumentationSite] = []
    for finding in ledger.held_findings(style_ledger.HeldFindingsInState("filed")):
        if (not isinstance(finding.state, style_ledger.Filed)
                or finding.build_ticket not in (style_ledger.NoBuildTicket(), style_ledger.BuildTicket(ticket_id))
                or not any(cell.rule == finding.rule and (finding.path == cell.path
                           or finding.path.startswith(cell.path + "/")) for cell in cells)):
            continue
        issue = finding.state.proposal
        if issue not in decisions:
            if not issue.is_file():
                continue
            decisions[issue] = Issue(issue, frontmatter(issue))
        if not decision_approves(decisions[issue], frozenset({style_ledger.base_rule(finding.rule)}),
                                 ledger.ticket_crate(ticket_id)):
            continue
        if base not in trees:
            trees[base] = style_footprint.RevisionTree(ledger.repo, base)
        original = trees[base]
        if finding.path not in original.paths:
            continue
        anchor = ledger.finding_anchor(finding)
        if isinstance(anchor, style_ledger.NeedsJudgment):
            continue
        read = anchor.commit
        if read not in trees:
            trees[read] = style_footprint.RevisionTree(ledger.repo, read)
        source = trees[read]
        if finding.path not in source.paths:
            continue
        old = finding_sites.SourceSites(source.text(finding.path))
        current = finding_sites.SourceSites(original.text(finding.path))
        patch = git(ledger.repo, "diff", "--no-ext-diff", "--no-textconv", "--unified=0", read, base, "--", finding.path)
        line = finding_sites.unchanged_lines(patch, old, current).get(finding.line, 0)
        doc_lines = {number for comment in style_footprint.documentation_comments(current.source)
                     for number in range(comment.line, comment.line + len(comment.text.splitlines()))}
        if line in doc_lines:
            sites.append(style_footprint.ApprovedDocumentationSite(finding.path, line, current.lines[line - 1].rstrip("\r\n")))
    return tuple(sites)


def gate(repo: Path, ticket_id: str) -> int:
    """Run the existing gate against the selected source view."""
    try:
        with style_ledger.open_ledger(repo) as ledger:
            ledger.check_ticket_pipeline(ticket_id)
            with ticket_source(ledger, repo, ticket_id) as view:
                return gate_source(ledger, view.repo, ticket_id, git(repo, "rev-parse", view.commit + "^").strip() if view.isolated else "")
    except (OSError, sqlite3.Error, style_ledger.CheckCouldNotRun, style_footprint.CheckCouldNotRun,
            mechanical_classes.ClassListError) as error:
        print(f"error: {error}")
        return 2
    except ValueError as error:
        print(f"review: {error}")
        return 1


def gate_source(ledger: style_ledger.Ledger, repo: Path, ticket_id: str, source_base: str = "") -> int:
    """Read source from repo and approvals from the original ledger."""
    ticket = ledger.ticket_get(ticket_id)
    if ticket["state"] != "assigned":
        raise style_ledger.LedgerError(f"{ticket_id}: gate requires an assigned ticket")
    ledger.check_blocked_needs(ticket)
    origin = ledger.ticket_origin(ticket_id)
    if isinstance(origin, style_ledger.SelectedByCoverage):
        # The worktree is what the checkpoint commits: a removed cell's path is looked for there, its removal in HEAD.
        missing = ledger.unjudged_ticket_cells(ticket_id, "HEAD", lambda path: os.path.lexists(repo / path))
        if missing:
            for cell in missing:
                print(f"unjudged: {cell.rule} {cell.path}")
            return 1
        base = source_base or coverage_footprint_base(repo, ledger, origin.base)
        approval_arguments = [argument for site in approved_documentation_sites(ledger, ticket_id, base)
                              for argument in ("--approved-documentation-site", site.path, str(site.line), site.text)]
        result = subprocess.run([str(SCRIPTS / "lib/py"), str(SCRIPTS / "style/style_footprint.py"), "check",
                                 "--repo", str(repo), "--base", base, "--worktree", *approval_arguments], check=False)
        if result.returncode != 0:
            return 2 if result.returncode == 2 else 1
        return format_check(repo)
    approved = approved_ticket(ledger, ticket_id, origin)
    findings, moves, allowed = approved.findings, approved.moves, set(approved.allowed)
    # Widened paths and recorded needs permit edits without the reference checks for outside files.
    outside = changed_files(repo) - allowed - set(origin.widened)
    bindings = binding_pairs(findings)
    binding_checks = binding_worktree_checks(repo, bindings, origin.base)
    inline_pairs = tuple(check.pair for checks in binding_checks.values()
                         for check in checks.values() if isinstance(check, AppliedInlineModuleRename))
    pairs = approved_rename_pairs(findings, inline_pairs=inline_pairs)
    if outside:
        outside -= mechanical_files(repo, frozenset(PurePosixPath(finding.rule.partition(":")[2]).stem
                                                    for finding in findings), bindings)
    if outside:
        unique = unique_rename_mentions(repo, pairs, allowed) if pairs else frozenset[ApprovedRename]()
        modified = modified_reference_files(repo)
        refused = [path for path in sorted(outside)
                   if path not in modified or not (approved_reference_file(repo, path, pairs, unique)
                                                   or approved_module_file(repo, path, moves, pairs))]
        if refused:
            raise style_ledger.LedgerError("files outside approved findings: " + ", ".join(
                outside_refusal(path, moves) for path in refused))
    changed: list[FileRename] = []
    for move in moves:
        if not os.path.lexists(repo / move.new) and os.path.lexists(repo / move.old):
            continue
        declarations = approved_rename_pairs(tuple(finding for finding in findings if finding.path == move.old))
        if not approved_renamed_file(repo, move, moves, pairs, declarations=declarations):
            changed.append(move)
    if changed:
        raise style_ledger.LedgerError("renamed files with other changes: " + ", ".join(
            f"{moved.new} (renamed from {moved.old}: change is not only the rename)" for moved in changed))
    for move in moves:
        check = approved_renames.file_move_applied(move, lambda path: worktree_file(repo, path))
        if isinstance(check, RenameNotApplied):
            raise style_ledger.LedgerError(f"file rename not applied in {move.old}: expected {move.new}")
        if isinstance(check, NoAppliedCheck):
            raise style_ledger.LedgerError(f"cannot verify file rename from {move.old} to {move.new}")
    admission_failures: list[tuple[style_ledger.HeldFinding, OuterBindingBlocked | OuterBindingUnproved]] = []
    for finding in findings:
        current = worktree_file(repo, finding.path)
        source = current.decode(errors="replace") if isinstance(current, bytes) else approved_renames.CurrentRenameSourceUnavailable()
        admission = ledger.local_rename_admission(finding, finding.path, source,
                                                  companions=tuple(pair for pair in bindings.get(finding.path, ())
                                                                   if isinstance(binding_checks[finding.path][pair], AppliedInCode)))
        if isinstance(admission, OuterBindingBlocked | OuterBindingUnproved):
            admission_failures.append((finding, admission))
    blocked = tuple(admission_failures)
    if blocked:
        for finding, check in blocked:
            ledger.record_rename_block(finding.finding_id, check)
            print(f"review: {finding.finding_id}: {check.reason} in {finding.path}")
        return 1
    refusals: list[tuple[str, str]] = []
    moved_sources = {move.old: move.new for move in moves}
    for finding in findings:
        if finding.kind != "rename":
            continue
        rename = binding_rename(finding.kind, finding.before, finding.after, finding.line, finding.text)
        check = (binding_checks[finding.path][rename] if isinstance(rename, BindingRename)
                 else worktree_check(repo, finding, moved_sources))
        if not isinstance(check, AppliedInCode):
            reason = "not applied" if isinstance(check, RenameNotApplied) else "has no applied proof"
            refusals.append((finding.finding_id, f"{finding.before} -> {finding.after} {reason} in {finding.path}"))
        elif isinstance(check, AppliedInlineModuleRename):
            if reference := remaining_inline_module_reference(repo, check.pair.old):
                refusals.append((finding.finding_id, f"{check.pair.old} still occurs in {reference}"))
    ledger.record_gate_rename_refusals(ticket_id, refusals)
    if refusals:
        for finding, reason in refusals:
            print(f"review: {finding}: {reason}")
        return 1
    if format_check(repo):
        return 1
    print("approved proposal")
    return 0


CARGO_FMT_CHECK = ("cargo", "+nightly", "fmt", "--all", "--check", "--verbose", "--message-format", "short",
                   "--", "--verbose")
RUSTFMT_CHECK = ("rustfmt", "+nightly", "--check", "--files-with-diff")
FMT_ERROR = re.compile(r"(?im)^error\b")


@dataclass(frozen=True)
class CargoFormat:
    """What one `cargo +nightly fmt --all --check` run read: every file its module walk visited, and the visited files
    it would change. All paths are resolved."""

    visited: frozenset[Path]
    listed: frozenset[Path]


def format_check(repo: Path) -> int:
    """Print each changed .rs file of the worktree that is not formatted, and return 1 if there is one, else 0.

    `cargo +nightly fmt --all --check` judges each changed file that its module walk visits. Each other changed file
    (an orphan, a file in no workspace package, a file under a `mod` that rustfmt skips) goes to
    `rustfmt +nightly --check` by name with its package's edition. Both sides compare resolved paths, and a refusal
    names each changed path and the command that judged it. The check never writes a file, and a change with no .rs
    file runs neither command."""
    root = repo.resolve()
    changed: defaultdict[Path, list[str]] = defaultdict(list)
    for path in sorted(changed_files(repo)):
        if path.endswith(".rs") and (repo / path).is_file():
            target = (root / path).resolve()
            if not target.is_relative_to(root):
                raise style_ledger.CheckCouldNotRun(f"{path} resolves to {target}, outside the repo")
            changed[target].append(path)
    if not changed:
        return 0
    cargo = cargo_format(root)
    by_edition: defaultdict[str, list[Path]] = defaultdict(list)
    for target in changed:
        if target not in cargo.visited:
            by_edition[package_edition(root, target.relative_to(root).as_posix())].append(target)
    named = set[Path]().union(*(files_with_diff(root, edition, targets)
                                for edition, targets in sorted(by_edition.items())))
    judges = (("cargo +nightly fmt", cargo.listed), ("rustfmt +nightly", named))
    refusals = sorted((path, judge) for judge, listed in judges for target in listed & changed.keys()
                      for path in changed[target])
    for path, judge in refusals:
        print(f"review: not formatted ({judge}): {path}")
    return 1 if refusals else 0


def format_output(command: list[str], root: Path, label: str) -> tuple[int, list[str]]:
    """The exit code and the stdout lines of a format check run in root.

    Exit 0 passes whatever stderr holds (rustup info lines, config warnings). Exit 1 lists the files with a diff; an
    error line on stderr with it, such as a parse error, is a failure to run, and so is any other exit code."""
    from scripts.style import bulk_rename

    try:
        result = (bulk_rename.cargo_output(root, command) if command and Path(command[0]).name == "cargo"
                  else subprocess.run(command, cwd=root, capture_output=True, text=True, check=False))
    except OSError as error:
        raise style_ledger.CheckCouldNotRun(f"{label} could not run: {error}") from error
    error = FMT_ERROR.search(result.stderr) if result.returncode == 1 else None
    if result.returncode not in (0, 1) or error:
        detail = result.stderr[error.start():] if error else result.stderr
        raise style_ledger.CheckCouldNotRun(f"{label} failed: "
                                            + (detail.strip() or result.stdout.strip() or f"exit {result.returncode}"))
    return result.returncode, [line for line in result.stdout.splitlines() if line.strip()]


def listed_files(code: int, lines: list[str], label: str) -> frozenset[Path]:
    """The resolved files that a check run lists with a diff: each line that is an absolute .rs path. Every other line
    (verbose notes, config file lines, timings) is not read. Exit 0 lists no file whatever stdout holds; exit 1 must
    list one."""
    if code == 0:
        return frozenset()
    listed = frozenset(Path(line).resolve() for line in lines if line.endswith(".rs") and Path(line).is_absolute())
    if not listed:
        raise style_ledger.CheckCouldNotRun(f"{label} failed: " + ("\n".join(lines) or f"exit {code}"))
    return listed


def cargo_format(root: Path) -> CargoFormat:
    """The files that `cargo +nightly fmt --all --check` visits, from rustfmt's `Formatting <path>` lines, and the
    files it lists with a diff."""
    label = "cargo +nightly fmt --check"
    code, lines = format_output(list(CARGO_FMT_CHECK), root, label)
    visited = frozenset((root / line.removeprefix("Formatting ")).resolve()
                        for line in lines if line.startswith("Formatting "))
    return CargoFormat(visited, listed_files(code, lines, label))


def files_with_diff(root: Path, edition: str, targets: list[Path]) -> frozenset[Path]:
    """The resolved files that `rustfmt +nightly --check` lists for targets, read with edition."""
    label = "rustfmt +nightly --check"
    code, lines = format_output([*RUSTFMT_CHECK, "--edition", edition, *map(str, targets)], root, label)
    return listed_files(code, lines, label)


def package_edition(root: Path, path: str) -> str:
    """The edition cargo gives the package that holds path: the nearest Cargo.toml with a `[package]` table, its
    `edition`, the workspace's `[workspace.package]` edition under `edition.workspace = true`, else 2015."""
    manifests: list[dict[str, object]] = []
    for folder in (root / path).parents:
        if not folder.is_relative_to(root):
            break
        if (folder / "Cargo.toml").is_file():
            try:
                manifests.append(tomllib.loads((folder / "Cargo.toml").read_text()))
            except (UnicodeError, tomllib.TOMLDecodeError) as error:
                raise style_ledger.CheckCouldNotRun(f"{folder / 'Cargo.toml'}: {error}") from error
    for index, manifest in enumerate(manifests):
        package = manifest.get("package")
        if not isinstance(package, dict):
            continue
        edition = cast(dict[str, object], package).get("edition", "2015")
        if isinstance(edition, dict) and cast(dict[str, object], edition).get("workspace") is True:
            edition = workspace_edition(manifests[index:])
        if isinstance(edition, str):
            return edition
        raise style_ledger.CheckCouldNotRun(f"{path}: its package has no edition that rustfmt can take")
    raise style_ledger.CheckCouldNotRun(f"{path} is in no package, so rustfmt has no edition for it")


def workspace_edition(manifests: list[dict[str, object]]) -> object:
    """The `[workspace.package]` edition of the first manifest with a `[workspace]` table, or None."""
    for manifest in manifests:
        workspace = manifest.get("workspace")
        if isinstance(workspace, dict):
            shared = cast(dict[str, object], workspace).get("package")
            return cast(dict[str, object], shared).get("edition") if isinstance(shared, dict) else None
    return None


def mechanical_files(repo: Path, ticket_rules: frozenset[str],
                     renames: Mapping[str, tuple[BindingRename, ...]] = mechanical_classes.NO_BINDING_RENAMES) -> frozenset[str]:
    """The changed files of the worktree that the proof of a class in `mechanical_classes.toml` explains, for a class
    with a rule in ticket_rules (the rule names of the ticket's findings). Such a change needs no approval. A proven
    item move gives the file each item leaves, the file it moves to, the parent file that gains the new `mod` line,
    and each file with a re-pointed path or a use line of the move. A proven lint removal gives each file whose whole
    edit removes stale lint names. A binding proof accounts for every edit at a path using its approved local name
    pairs. A changed file that no proof explains stays outside."""
    changes = style_footprint.changes_between(repo, "HEAD", style_footprint.worktree_commit(repo))
    return mechanical_classes.explained_files(changes, style_footprint.RevisionTree(repo, "HEAD"), ticket_rules, renames)


def synced_tip(ledger: style_ledger.Ledger) -> str:
    return ledger.synced_commit()


def synced_style_branch(ledger: style_ledger.Ledger) -> str:
    with closing(sqlite3.connect(ledger.database, timeout=style_ledger.BUSY_TIMEOUT_SECONDS)) as connection:
        rows = cast(list[tuple[str]], connection.execute("SELECT style_branch FROM sync WHERE id=1").fetchall())
    return rows[0][0] if rows else ""


def coverage_footprint_base(repo: Path, ledger: style_ledger.Ledger, recorded_base: str) -> str:
    """Exclude style-branch work taken in since the ticket's recorded start."""
    branch = synced_style_branch(ledger)
    if not branch:
        return recorded_base
    resolved = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{branch}^{{commit}}"],
                              capture_output=True, text=True, check=False)
    if resolved.returncode == 1:
        return recorded_base
    if resolved.returncode:
        raise style_ledger.CheckCouldNotRun(resolved.stderr.strip() or "git rev-parse failed")
    merged = subprocess.run(["git", "-C", str(repo), "merge-base", "HEAD", resolved.stdout.strip()],
                            capture_output=True, text=True, check=False)
    if merged.returncode == 1:
        return recorded_base
    if merged.returncode:
        raise style_ledger.CheckCouldNotRun(merged.stderr.strip() or "git merge-base failed")
    base = merged.stdout.strip()
    ancestry = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", recorded_base, base],
                              capture_output=True, text=True, check=False)
    if ancestry.returncode == 1:
        return recorded_base
    if ancestry.returncode:
        raise style_ledger.CheckCouldNotRun(ancestry.stderr.strip() or "git merge-base --is-ancestor failed")
    return base


@dataclass(frozen=True)
class BatchLimits:
    files: int
    lines: int
    floor: int


_READ_LIMITS = BatchLimits(25, 5000, 10)
_STRUCTURE_LIMITS = BatchLimits(6, 3000, 5)


@dataclass(frozen=True)
class UnstoredLineCounts:
    """A standalone slice read has no ledger for stored counts."""


_UNSTORED_LINE_COUNTS = UnstoredLineCounts()


def source_line_counts(repo: Path, tip: str, files: tuple[str, ...],
                       ledger: style_ledger.Ledger | UnstoredLineCounts = _UNSTORED_LINE_COUNTS) -> dict[str, int]:
    """Read source lengths through one batch, with ledger storage when available."""
    if not files:
        return {}
    if isinstance(ledger, style_ledger.Ledger):
        return ledger.line_counts(tip, files)
    cache = style_ledger.GitReadCache(repo)
    cache.read(tip, files)
    blobs = cache.tip(tip).blobs
    return {path: len(cache.contents[blobs[path]].decode().replace("\r\n", "\n").replace("\r", "\n").splitlines())
            if path in blobs else len(git(repo, "show", f"{tip}:{path}").splitlines())
            for path in files}


def read_slices(repo: Path, tip: str, files: tuple[str, ...], limits: BatchLimits = _READ_LIMITS,
                *, ledger: style_ledger.Ledger | UnstoredLineCounts = _UNSTORED_LINE_COUNTS) -> tuple[tuple[str, ...], ...]:
    """Keep directories together, splitting only an oversized directory."""
    directories: dict[str, list[str]] = defaultdict(list)
    present = style_proposals.files_at(repo, tip, files)
    lengths = source_line_counts(repo, tip, tuple(present), ledger)
    for path in sorted(present):
        directories[str(PurePosixPath(path).parent)].append(path)
    groups: list[tuple[str, ...]] = []
    for directory in sorted(directories, key=lambda path: PurePosixPath(path).parts):
        paths = tuple(directories[directory])
        if len(paths) > limits.files or sum(lengths[path] for path in paths) > limits.lines:
            groups.extend((path,) for path in paths)
        else:
            groups.append(paths)
    return balanced_slices(tuple(groups), lengths, limits)


def balanced_slices(groups: tuple[tuple[str, ...], ...], lengths: dict[str, int],
                    limits: BatchLimits = _READ_LIMITS) -> tuple[tuple[str, ...], ...]:
    """Prefer feasible lower bounds before minimizing and balancing slice sizes."""
    costs = {len(groups): (0, 0, 0)}
    ends: dict[int, int] = {}
    for start in reversed(range(len(groups))):
        files, lines = 0, 0
        options: list[tuple[tuple[int, int, int], int]] = []
        for end in range(start + 1, len(groups) + 1):
            files += len(groups[end - 1])
            lines += sum(lengths[path] for path in groups[end - 1])
            if end > start + 1 and (files > limits.files or lines > limits.lines):
                break
            tail = costs[end]
            options.append(((tail[0] + int(files < limits.floor), tail[1] + 1, tail[2] + files * files), end))
        costs[start], ends[start] = min(options)
    result: list[tuple[str, ...]] = []
    start = 0
    while start < len(groups):
        end = ends[start]
        result.append(tuple(path for group in groups[start:end] for path in group))
        start = end
    return tuple(result)


def blocked_by_structure(cell: style_ledger.Cell, structure: tuple[style_ledger.Cell, ...]) -> bool:
    """A file cell waits for the structure cells at its own file; a crate cell waits for every one in its crate."""
    return any(blocker.crate == cell.crate and cell.path in (cell.crate, blocker.path)
               for blocker in structure)


def _is_name_bindings_rule(rule_id: str) -> bool:
    return PurePosixPath(rule_id.removesuffix("#uncovered")).name == "name-bindings-to-match-parameters.md"


def _is_when_to_split_rule(rule_id: str) -> bool:
    return PurePosixPath(rule_id.removesuffix("#uncovered")).name == "when-to-split-a-module.md"


@dataclass(frozen=True)
class RefillCells:
    """The cells one refill weighs.

    Ranking and structure blocking read every cell in cells. No ticket takes a cell in judged_at_base: it is one of
    the unit's own stale cells in its pilot scope, and a ticket at the unit tip cannot change it. No ticket takes a
    cell at a path in absent_at_base: a commit after the synced tip deleted its file, so the unit tip has no file there.
    """

    cells: tuple[style_ledger.Cell, ...]
    judged_at_base: frozenset[style_ledger.Cell]
    absent_at_base: frozenset[str]
    # The files where the unit's family waits for a family ranked above it; no ticket takes a cell at one.
    waits: Mapping[str, style_proposals.RankWait]


@dataclass(frozen=True)
class NewRefillObservation:
    """A direct caller starts a separate selection observation."""


_NEW_REFILL_OBSERVATION = NewRefillObservation()



@dataclass(frozen=True)
class ProposalFileIdentity:
    """The file identity used for one parsed proposal status."""

    modified_ns: int
    size: int


@dataclass(frozen=True)
class ProposalStatus:
    """The parsed open status of one proposal file identity."""

    identity: ProposalFileIdentity
    is_open: bool


@dataclass(frozen=True)
class HeldSiteCells:
    """The held-site filter result for observed cells, definitions, and proposal statuses."""

    source: tuple[style_ledger.Cell, ...]
    definitions: tuple[tuple[str, rules.Rule], ...]
    eligible: tuple[style_ledger.Cell, ...]
    proposals: tuple[tuple[Path, bool], ...]


@dataclass(frozen=True)
class UnreadHeldSiteCells:
    """This observation has no held-site filter result."""



class RefillContext:
    """Share finding rows and eligible groups between selection observations."""

    def __init__(self, ledger: style_ledger.Ledger) -> None:
        self.ledger: style_ledger.Ledger = ledger
        self.version: tuple[int, int, bool] = (-1, -1, False)
        self.tickets: list[tuple[rules.Family, PilotScope, Mapping[rules.Family, PilotScope], RefillCells,
                                 frozenset[str], BusyFiles, tuple[TicketSelection, ...]]] = []
        self.held: dict[tuple[str, str], list[style_ledger.HeldFinding]] = {}
        self.judgments: dict[tuple[str, str], str] = {}
        self.filtered: HeldSiteCells | UnreadHeldSiteCells = UnreadHeldSiteCells()
        self.proposal_statuses: dict[Path, ProposalStatus] = {}
        self.rule_changes: dict[tuple[str, str], bool] = {}
        self.rule_texts: dict[tuple[str, str], bool] = {}
        self.current_held_texts: dict[tuple[str, str], bool] = {}
        self.blobs: dict[tuple[str, str], str] = {}
        # Paths deleted on the unit tip since the synced tip, by (synced tip, unit tip).
        self.deleted: dict[tuple[str, str], frozenset[str]] = {}
        self.reader: style_proposals.GitProposalReader = style_proposals.GitProposalReader(ledger)

    def observe(self) -> None:
        """Discard mutable facts after a write, while callers retain earlier stage values."""
        version = self.ledger.selection_version()
        if self.version != version:
            self.version = version
            self.tickets.clear()
            self.filtered = UnreadHeldSiteCells()
            self.rule_changes.clear()
            self.rule_texts.clear()
            self.current_held_texts.clear()
            self.blobs.clear()
            self.deleted.clear()
            self.held.clear()
            for finding in self.ledger.held_findings(style_ledger.AllHeldFindings()):
                if not isinstance(finding.state, style_ledger.Waived | style_ledger.Built | style_ledger.Withdrawn):
                    self.held.setdefault((finding.rule, finding.path), []).append(finding)
            self.judgments = self.ledger.latest_held_judgments()


    def proposal_is_open(self, path: Path) -> bool:
        """Parse a proposal again only after its file identity changes."""
        try:
            status = path.stat()
        except OSError:
            _ = self.proposal_statuses.pop(path, None)
            return frontmatter(path).get("status") == ["open"]
        identity = ProposalFileIdentity(status.st_mtime_ns, status.st_size)
        previous = self.proposal_statuses.get(path)
        if previous is None or previous.identity != identity:
            previous = ProposalStatus(identity, frontmatter(path).get("status") == ["open"])
            self.proposal_statuses[path] = previous
        return previous.is_open

    def rule_changed(self, finding: style_ledger.HeldFinding, definitions: Mapping[str, rules.Rule]) -> bool:
        """Compare each held rule pin once per observation."""
        key = (finding.rule, finding.rule_blob)
        if key not in self.rule_changes:
            self.rule_changes[key] = style_ledger.rule_changed_since_judged(finding, definitions)
            definition = definitions.get(style_ledger.base_rule(finding.rule))
            if definition is not None:
                self.rule_texts[(definition.rule_id, finding.rule_blob)] = not self.rule_changes[key]
        return self.rule_changes[key]

    def rule_text_unchanged(self, blob: str, definition: rules.Rule) -> bool:
        """Share pin comparisons between held findings and their judgments."""
        key = (definition.rule_id, blob)
        if key not in self.rule_texts:
            self.rule_texts[key] = rules.judged_text_unchanged(blob, definition)
        return self.rule_texts[key]

    def judgment_text_current(self, key: tuple[str, str], definitions: Mapping[str, rules.Rule]) -> bool:
        """Keep only the current-text result of each held judgment read."""
        if key not in self.current_held_texts:
            judgment = self.ledger.newest_held_judgment(*key)
            definition = definitions.get(style_ledger.base_rule(key[0]))
            self.current_held_texts[key] = (
                isinstance(judgment, style_ledger.NewestHeldJudgment) and definition is not None
                and self.rule_text_unchanged(judgment.inputs.rule_blob, definition))
        return self.current_held_texts[key]

    def blob(self, commit: str, path: str) -> str:
        """Read each source blob identity once per observation."""
        key = (commit, path)
        if key not in self.blobs:
            self.blobs[key] = self.reader.blob(commit, path)
        return self.blobs[key]

    def eligible_cells(self, cells: tuple[style_ledger.Cell, ...],
                       definitions: Mapping[str, rules.Rule]) -> tuple[style_ledger.Cell, ...]:
        """Share the held-site filter across families while observing changed proposal statuses."""
        self.observe()
        observed = self.filtered
        catalog = tuple(definitions.items())
        if isinstance(observed, HeldSiteCells):
            if (observed.source == cells and observed.definitions == catalog
                    and all(self.proposal_is_open(path) == is_open for path, is_open in observed.proposals)):
                return observed.eligible
            self.tickets.clear()
            if observed.definitions != catalog:
                self.rule_changes.clear()
                self.rule_texts.clear()
                self.current_held_texts.clear()
        proposals: dict[Path, bool] = {}
        eligible = held_site_cells(self.ledger, cells, definitions, self, proposals)
        self.filtered = HeldSiteCells(cells, catalog, eligible, tuple(proposals.items()))
        return eligible


def held_site_cells(ledger: style_ledger.Ledger, cells: tuple[style_ledger.Cell, ...],
                    definitions: Mapping[str, rules.Rule], context: RefillContext,
                    proposals: dict[Path, bool]) -> tuple[style_ledger.Cell, ...]:
    """Exclude unchanged held sites with open proposals, independently of the unit family."""
    def proposal_is_open(path: Path) -> bool:
        if path not in proposals:
            proposals[path] = context.proposal_is_open(path)
        return proposals[path]

    tip = synced_tip(ledger)
    result: list[style_ledger.Cell] = []
    for cell in cells:
        key = (cell.rule, cell.path)
        findings = context.held.get(key, ())
        if (cell.state in ("open", "stale") and key in context.judgments and findings
                and not any(context.rule_changed(finding, definitions) for finding in findings)):
            if context.judgment_text_current(key, definitions) and all(isinstance(finding.state, style_ledger.Filed)
                                    and proposal_is_open(finding.state.proposal) for finding in findings):
                try:
                    previous = context.blob(context.judgments[key], cell.path)
                    current = context.blob(tip, cell.path)
                except style_ledger.GitReadFailed:
                    raise
                except style_ledger.LedgerError:
                    pass
                else:
                    if previous and previous == current:
                        continue
        result.append(cell)
    return tuple(result)


def _unit_tickets(family: rules.Family, cell: style_ledger.Cell) -> bool:
    return cell.family == family or (family == "modules" and cell.tier == "D")


def _refill_cells(ledger: style_ledger.Ledger, cells: tuple[style_ledger.Cell, ...], base: UnitBase, family: rules.Family,
                  scope: PilotScope, waits: Mapping[str, style_proposals.RankWait],
                  definitions: Mapping[str, rules.Rule],
                  context: RefillContext | NewRefillObservation = _NEW_REFILL_OBSERVATION) -> RefillCells:
    """Leave out unchanged held sites with open proposals, and find the unit's cells a ticket at its tip cannot change."""
    if isinstance(context, NewRefillObservation):
        context = RefillContext(ledger)
    result = context.eligible_cells(cells, definitions)
    own = (cell for cell in result if _unit_tickets(family, cell) and crate_in_scope(scope, cell.crate))
    if not isinstance(base, UnitBranchTip):
        return RefillCells(result, frozenset(), frozenset(), waits)
    commits = (synced_tip(ledger), base.commit)
    absent = context.deleted.get(commits)
    if absent is None:
        # Three dots diff from the merge base, so only commits on the unit tip after the synced tip count as deletes.
        absent = context.deleted[commits] = frozenset(filter(None, git(
            ledger.repo, "diff", "-z", "--no-renames", "--name-only", "--diff-filter=D", "...".join(commits)).split("\0")))
    return RefillCells(result, frozenset(ledger.judged_at_base(own, base.commit)), absent, waits)


def candidate_tickets(repo: Path, ledger: style_ledger.Ledger, busy: BusyFiles,
                      family: rules.Family, scope: PilotScope = _ALL_CRATES,
                      family_scopes: Mapping[rules.Family, PilotScope] = _ALL_FAMILY_SCOPES,
                      *, base: UnitBase, first_files: frozenset[str] = _NO_FIRST_FILES) -> tuple[TicketSelection, ...]:
    with ledger.finding_reads():
        context = RefillContext(ledger)
        definitions = {rule.rule_id: rule for rule in rules.load_rules(repo)}
        cells = tuple(ledger.cells())
        waits = style_proposals.ranked_work(ledger, cells, family_scopes).waits(family)
        return _tickets_from(repo, ledger, busy, family, scope, family_scopes,
                             _refill_cells(ledger, cells, base, family, scope, waits, definitions, context), first_files,
                             context)


def _tickets_from(repo: Path, ledger: style_ledger.Ledger, busy: BusyFiles, family: rules.Family, scope: PilotScope,
                  family_scopes: Mapping[rules.Family, PilotScope], refill: RefillCells,
                  first_files: frozenset[str], context: RefillContext) -> tuple[TicketSelection, ...]:
    context.observe()
    for old_family, old_scope, old_scopes, old_refill, old_first, old_busy, tickets in context.tickets:
        if (family, scope, family_scopes, refill, first_files, busy) == (
                old_family, old_scope, old_scopes, old_refill, old_first, old_busy):
            return tickets
    pending: list[style_ledger.Cell] = []
    stale: dict[str, int] = defaultdict(int)
    blocked: dict[str, int] = defaultdict(int)
    structure_crates: set[str] = set()
    for cell in refill.cells:
        stale[cell.crate] += cell.state == "stale"
        if cell.state in ("open", "stale"):
            pending.append(cell)
            if cell.tier == "D":
                structure_crates.add(cell.crate)
            elif (cell.family is not None and cell.family != "modules" and cell.family in family_scopes
                  and crate_in_scope(family_scopes[cell.family], cell.crate)):
                blocked[cell.crate] += 1
    crates = sorted(stale, key=lambda crate: (-stale[crate], crate))
    if family == "modules":
        crates = sorted(structure_crates, key=lambda crate: (-blocked[crate], -stale[crate], crate)) + [
            crate for crate in crates if crate not in structure_crates
        ]
    tip = synced_tip(ledger)
    result: list[TicketSelection] = []
    for crate in crates:
        if not crate_in_scope(scope, crate):
            continue
        structure = tuple(cell for cell in pending if cell.crate == crate and cell.tier == "D")
        if structure:
            if family == "modules":
                manifest = str(PurePosixPath(crate) / "Cargo.toml")
                ticketed = tuple(cell for cell in structure
                                 if cell not in refill.judged_at_base and cell.path not in refill.absent_at_base)
                manifest_cells = tuple(cell for cell in ticketed if cell.path == crate)
                file_cells = tuple(cell for cell in ticketed if cell.path != crate)
                available = {cell.path for cell in file_cells}
                if manifest_cells:
                    available.add(manifest)
                available = {path for path in available if not busy.contains(path)}
                sites_by_rule = {rule_id: ledger.listed_sites(rule_id, crate)
                                 for rule_id in sorted({cell.rule for cell in structure})}
                for files in sorted(read_slices(repo, tip, tuple(sorted(available)), _STRUCTURE_LIMITS, ledger=ledger)):
                    batch_cells = tuple(cell for cell in file_cells if cell.path in files)
                    if manifest in files:
                        batch_cells += manifest_cells
                    rule_ids = tuple(sorted({cell.rule for cell in batch_cells}))
                    sites = tuple(site for rule_id in rule_ids for site in sites_by_rule[rule_id]
                                  if site.path in files)
                    result.append(TicketSelection("structure", family, crate, files, rule_ids, sites=sites,
                                                  cells=tuple(sorted((cell.rule, cell.path) for cell in batch_cells))))
                continue
        own = tuple(cell for cell in pending if cell.crate == crate and cell.family == family
                    and cell not in refill.judged_at_base and cell.path not in refill.absent_at_base
                    and cell.path not in refill.waits
                    and not busy.contains(cell.path) and not blocked_by_structure(cell, structure))
        for rule_id in sorted({cell.rule for cell in own if cell.tier == "B"}):
            files = {cell.path for cell in own if cell.rule == rule_id}
            sites_by_file: dict[str, list[style_ledger.ListedSite]] = defaultdict(list)
            for site in ledger.listed_sites(rule_id, crate):
                if site.path in files:
                    sites_by_file[site.path].append(site)
            packed: list[style_ledger.ListedSite] = []
            for path in sorted(sites_by_file):
                sites = sites_by_file[path]
                if packed and len(packed) + len(sites) > 150:
                    result.append(TicketSelection("listed", family, crate, tuple(dict.fromkeys(site.path for site in packed)),
                                                  (rule_id,), rule_id, tuple(packed)))
                    packed = []
                packed.extend(sites)
            if packed:
                result.append(TicketSelection("listed", family, crate, tuple(dict.fromkeys(site.path for site in packed)),
                                              (rule_id,), rule_id, tuple(packed)))
        read_rules: dict[str, set[str]] = defaultdict(set)
        for cell in own:
            if cell.tier == "C":
                read_rules[cell.path].add(cell.rule)
        by_rules: dict[tuple[str, ...], list[str]] = defaultdict(list)
        for path, rule_ids in sorted(read_rules.items()):
            name_bindings = tuple(sorted(rule_id for rule_id in rule_ids if _is_name_bindings_rule(rule_id)))
            other_rules = tuple(sorted(rule_id for rule_id in rule_ids if not _is_name_bindings_rule(rule_id)))
            for group in (name_bindings, other_rules):
                if group:
                    by_rules[group].append(path)
        for rule_ids, paths in sorted(by_rules.items()):
            priority = tuple(path for path in paths if path in first_files)
            remaining = tuple(path for path in paths if path not in first_files)
            for group in (priority, remaining):
                if group:
                    for files in read_slices(repo, tip, group, ledger=ledger):
                        result.append(TicketSelection("read", family, crate, files, rule_ids))
    tickets = tuple(sorted(result, key=lambda ticket: not first_files.intersection(ticket.files)))
    context.tickets.append((family, scope, family_scopes, refill, first_files, busy, tickets))
    return tickets


def family_rank(family: rules.Family) -> int:
    ranked = (*rules.FAMILY_RANKS, *(family for family in FAMILIES if family not in rules.FAMILY_RANKS))
    return ranked.index(family)


def blocked_cell_counts(cells: tuple[style_ledger.Cell, ...],
                        scopes: Mapping[rules.Family, PilotScope]) -> Mapping[str, int]:
    return Counter(cell.crate for cell in cells if cell.state in ("open", "stale") and cell.tier != "D"
                   and cell.family is not None and cell.family in scopes
                   and crate_in_scope(scopes[cell.family], cell.crate))


def work_order(kind: str, family: rules.Family, crate: str,
               blocked: Mapping[str, int]) -> tuple[bool, int, int]:
    return kind != "structure", -blocked.get(crate, 0) if kind == "structure" else 0, family_rank(family)


def ranked_candidates(repo: Path, ledger: style_ledger.Ledger, busy: BusyFiles,
                      families: tuple[rules.Family, ...], scope: PilotScope,
                      scopes: Mapping[rules.Family, PilotScope], base: UnitBase,
                      first_files: frozenset[str], definitions: Mapping[str, rules.Rule],
                      cells: tuple[style_ledger.Cell, ...], *,
                      context: RefillContext | NewRefillObservation = _NEW_REFILL_OBSERVATION) -> tuple[TicketSelection, ...]:
    """Rank owned work by tier D, blocked cells, and family rank."""
    if isinstance(context, NewRefillObservation):
        with ledger.finding_reads():
            return ranked_candidates(repo, ledger, busy, families, scope, scopes, base, first_files, definitions, cells,
                                     context=RefillContext(ledger))
    ranked = style_proposals.ranked_work(ledger, cells, scopes)
    blocked = blocked_cell_counts(cells, scopes)
    candidates = tuple(ticket for family in families for ticket in _tickets_from(
        repo, ledger, busy, family, scope, scopes,
        _refill_cells(ledger, cells, base, family, scope, ranked.waits(family), definitions, context), first_files, context))
    return tuple(sorted(candidates, key=lambda ticket: work_order(ticket.kind, ticket.family, ticket.crate, blocked)))


@dataclass(frozen=True)
class ReadWindow:
    start: int
    end: int


_NO_READ_WINDOWS: Mapping[str, tuple[ReadWindow, ...]] = MappingProxyType({})
_NO_FINDING_NEEDS: Mapping[str, tuple[str, ...]] = MappingProxyType({})


def read_windows(text: str) -> tuple[ReadWindow, ...]:
    """Balance line ranges, keeping a file's top-level test module apart."""
    lines = len(text.splitlines())
    cuts = [0, lines]
    for match in re.finditer(r"(?m)^[ \t]*#\s*\[\s*cfg\s*\(\s*test\s*\)\s*\]", text):
        prefix = style_footprint.tokens(text[:match.start()])
        depth = sum(token.value in ("{", "(", "[") for token in prefix) - sum(
            token.value in ("}", ")", "]") for token in prefix)
        if depth or any(token.kind == "unknown" for token in prefix):
            continue
        following = [token.value for token in style_footprint.tokens(text[match.end():])]
        cursor = 0
        while following[cursor:cursor + 2] == ["#", "["]:
            cursor += 2
            brackets = 1
            while cursor < len(following) and brackets:
                brackets += int(following[cursor] == "[") - int(following[cursor] == "]")
                cursor += 1
        if following[cursor:cursor + 1] == ["pub"]:
            cursor += 1
            if following[cursor:cursor + 1] == ["("]:
                cursor += 1
                parentheses = 1
                while cursor < len(following) and parentheses:
                    parentheses += int(following[cursor] == "(") - int(following[cursor] == ")")
                    cursor += 1
        if following[cursor:cursor + 1] != ["mod"]:
            continue
        cut = text.count("\n", 0, match.start())
        if cut:
            cuts.insert(1, cut)
        break
    windows: list[ReadWindow] = []
    for start, end in zip(cuts, cuts[1:]):
        length = end - start
        count = (length + 299) // 300
        if not count:
            continue
        size, extra = divmod(length, count)
        for index in range(count):
            finish = start + size + int(index < extra)
            windows.append(ReadWindow(start + 1, finish))
            start = finish
    return tuple(windows)


class CrateTargets(Enum):
    NO_PACKAGE = "no-package"
    LIBRARY = "library"
    BINARY_ONLY = "binary-only"


def _is_two_judge_ticket(ticket: style_ledger.TicketRecord,
                         texts: tuple[style_ledger.PinnedRuleText, ...]) -> bool:
    return (ticket["kind"] == "read" and ticket["family"] == "names"
            and not any(_is_name_bindings_rule(pinned.rule_id) for pinned in texts))


def mechanical_class_lines() -> list[str]:
    """The unit's lines for the classes of `mechanical_classes.toml`: the apply rule, then one line per class."""
    return ["Apply a finding of a mechanical class without asking only when `style_footprint.py check` finds the "
            + "whole change mechanical. Hold it when the change adds an allow or changes code that the proof does not "
            + "explain:",
            *(f"- `{entry.name}` ({', '.join(f'`{rule}`' for rule in entry.rules)}): {entry.summary}"
              for entry in mechanical_classes.classes())]


class ReviewScope(Enum):
    PRODUCTION = "production"
    TEST_ONLY = "test-only"


def production_text(source: str) -> str:
    """Keep all text outside the shared parser's exact cfg(test) item ranges, including comments."""
    tokens = style_footprint.token_spans(source)
    spans = style_footprint.cfg_test_items(tuple(token.token.value for token in tokens))
    kept: list[str] = []
    cursor = 0
    for start, end in spans:
        if tokens[start].start >= cursor:
            kept.append(source[cursor:tokens[start].start])
            cursor = tokens[end - 1].end
    return "".join((*kept, source[cursor:]))


def ticket_review_scope(repo: Path, ticket: style_ledger.TicketRecord,
                        findings: tuple[style_ledger.HeldFinding, ...]) -> ReviewScope:
    """Prove every approved replacement leaves production text unchanged; unknown sites require review."""
    if not findings or ticket["widened"]:
        return ReviewScope.PRODUCTION
    sources = style_footprint.RevisionTree(repo, ticket["base"])
    for path in {finding.path for finding in findings}:
        if path not in sources.paths or not path.endswith(".rs"):
            return ReviewScope.PRODUCTION
        if style_footprint.test_file(sources, path):
            continue
        original = source = sources.text(path)
        for finding in sorted((finding for finding in findings if finding.path == path), key=lambda finding: -finding.line):
            lines = source.splitlines(keepends=True)
            if not finding.before or not 1 <= finding.line <= len(lines):
                return ReviewScope.PRODUCTION
            start = sum(map(len, lines[:finding.line - 1]))
            offset = source.find(finding.before, start)
            if not start <= offset < start + len(lines[finding.line - 1]):
                return ReviewScope.PRODUCTION
            source = source[:offset] + finding.after + source[offset + len(finding.before):]
        try:
            unchanged = production_text(original) == production_text(source)
        except style_footprint.UnreadableTokenSpans:
            return ReviewScope.PRODUCTION
        if not unchanged:
            return ReviewScope.PRODUCTION
    return ReviewScope.TEST_ONLY


def phase_text(ticket: style_ledger.TicketRecord, texts: tuple[style_ledger.PinnedRuleText, ...], plan: Path,
               context: str, held_findings: tuple[style_ledger.HeldFinding, ...] = (),
               file_windows: Mapping[str, tuple[ReadWindow, ...]] = _NO_READ_WINDOWS,
               crate_targets: CrateTargets = CrateTargets.LIBRARY,
               proposal_cells: tuple[style_ledger.ProposalCell, ...] = (),
               waived_findings: tuple[style_ledger.HeldFinding, ...] = (),
               review_scope: ReviewScope = ReviewScope.PRODUCTION,
               needs_by_finding: Mapping[str, tuple[str, ...]] = _NO_FINDING_NEEDS) -> str:
    ticket_id = ticket["id"]
    number = ticket_id
    rule_lines = [f"- `{text.rule_id}`: `{plan.parent.parent / 'rules' / (text.blob + '.md')}` (blob `{text.blob}`)" for text in texts]
    sites = [f"- {json.dumps(site, sort_keys=True, ensure_ascii=False)}" for site in ticket["sites"]]
    uncovered = [f"- `{pinned.rule_id}` uncovered: {match.group(1).strip()}"
                 for pinned in texts
                 if ticket["kind"] == "structure" or pinned.rule_id.endswith("#uncovered")
                 for match in re.finditer(r"(?m)^\s+uncovered:\s*(.+)$", pinned.text.decode())]
    two_judges = _is_two_judge_ticket(ticket, texts)
    workers = ("2 judges, blind to each other; each judges every window of every file, "
               + "then the first judge applies the mechanical fixes.") if two_judges else (
        "1 writer; no tester." if ticket["kind"] == "proposal" and held_findings and not ticket["widened"]
        and (all(finding.kind == "rename" for finding in held_findings) or review_scope == ReviewScope.TEST_ONLY) else (
        "2 writers; split files by subtree." if len(ticket["files"]) > 12 else (
            "1 writer + 1 tester; the tester opens as impl and re-reads the diff against the pinned rules."
        )
    ))
    per_file_structure = ticket["kind"] == "structure" and bool(ticket["cells"])
    manifest_rules = [rule for rule, path in ticket["cells"] if path == ticket["crate"]]
    owned_lines = (["Owned pending verdict cells (record only these rule/path pairs):"]
                   + [f"- `{rule}` · `{path}`" for rule, path in ticket["cells"]]) if per_file_structure else []
    held_lines = (["Already-held findings: do not hold these again; record held for a file whose finding still stands."]
                  + [f"- {finding.finding_id} · {finding.rule} · {finding.path}:{finding.line} · {finding.text}"
                     + (f" · {finding.rename_disposition.reason}" if isinstance(
                         finding.rename_disposition, OuterBindingBlocked | OuterBindingUnproved) else "")
                     for finding in held_findings]) if per_file_structure and held_findings else []
    waived_lines = (["Waived by the user: do not hold these again. Record waived for a cell whose only findings are these."]
                    + [f"- {finding.finding_id} · {finding.rule} · {finding.path}:{finding.line} · {finding.text}"
                       for finding in waived_findings]) if per_file_structure and waived_findings else []
    approved = ticket["kind"] == "proposal"
    file_plans = style_ledger.ticket_file_renames(held_findings) if approved else {}
    if isinstance(file_plans, style_ledger.RefusedReservation):
        raise style_ledger.LedgerError(file_plans.reason)
    # The gate takes reference edits in other files only for these pairs, so the text names them.
    pairs = approved_rename_pairs(held_findings)
    own_file_renames = any(finding.kind == "rename" and not file_plans.get(finding.finding_id)
                           and approved_rename(finding.kind, finding.before, finding.after) not in pairs
                           for finding in held_findings)
    # A proposal ticket names its exact cells, because the ledger refuses a tier B cell at a file with no listed site.
    removed_line = "Record a cell whose file this ticket deletes with `--verdict removed`; the ledger finds the commit that deleted it."
    record_lines = ([f"Record exactly these cells, each with `style_ledger.py record --ticket {ticket_id} --rule <rule> --path <file>`; "
                     + "the ledger takes its pinned rule blob:"] + [f"- `{cell.rule}` · `{cell.path}`" for cell in proposal_cells] + [removed_line]
                    if proposal_cells else ["Record no cell: the ledger takes no cell of this ticket."]) if approved else [
        f"Record every judged cell with `style_ledger.py record --ticket {ticket_id}`; the ledger takes its pinned rule blob.",
        removed_line]
    files: list[str] = []
    for path in ticket["files"]:
        line = f"- `{path}`"
        if ticket["kind"] == "read":
            windows = file_windows[path]
            line += " — " + ("lines " + ", ".join(f"{window.start}-{window.end}" for window in windows)
                              if windows else "empty file")
        files.append(line)
    # A path that `widen` added is the ticket's work too; the line names who added it and why.
    files.extend(f"- {style_ledger.widened_line(widened)}" for widened in ticket["widened"])
    needed_by: dict[str, list[str]] = {}
    for finding_id, paths in needs_by_finding.items():
        for path in paths:
            if path not in ticket["files"]:
                needed_by.setdefault(path, []).append(finding_id)
    files.extend(f"- `{path}` — needed by finding {', '.join(identities)}" for path, identities in needed_by.items())
    authorization = (
        f"This ticket builds the approved proposal `{ticket['proposal']}`: its approved findings are this ticket's work. "
        + "Read the issue for its sites and before/after changes. " + style_ledger.FINDING_REPLACEMENT_GUIDANCE
        + " Hold every other non-mechanical finding. Package verification remains required."
        if approved else "Every structure finding is held as a proposal, except a finding of a mechanical class below. "
        + "Apply only mechanical findings from other tickets."
    )
    if approved:
        goal = (f"Apply the approved findings of `{ticket['proposal']}` in {len(ticket['files'])} "
                + f"{'file' if len(ticket['files']) == 1 else 'files'} of `{ticket['crate']}`.")
    elif per_file_structure:
        goal = f"Judge these {len(ticket['files'])} files of `{ticket['crate']}` against every pinned rule below."
    else:
        goal = f"Judge the {ticket['kind']} ticket for {ticket['family']} in `{ticket['crate']}` against every pinned rule below."
    return "\n".join([
        f"### Phase {number} — {ticket_id}  · status: todo", "", "#### Work Order", "", context, "",
        "**Goal:**", goal,
        "", "**Spec:**", *rule_lines, *sites, *uncovered, *owned_lines,
        authorization,
        *(["Also build the approved findings selected from: " + ", ".join(f"`{issue}`" for issue in sorted({
            finding.state.proposal for finding in held_findings if isinstance(finding.state, style_ledger.Filed)
            and str(finding.state.proposal) != ticket["proposal"]}))]
          if approved and any(isinstance(finding.state, style_ledger.Filed) and str(finding.state.proposal) != ticket["proposal"]
                 for finding in held_findings) else []),
        "Read only these pinned rule texts. A #uncovered rule is the parent rule's uncovered read.",
        *([f"`{ticket['crate']}` is binary-only (no library target): none of its items, `pub` or not, is public outside the crate."]
          if crate_targets is CrateTargets.BINARY_ONLY else []),
        *(["A conversion between the binding and the call passes through: `map_or`, `From::from`, `.into()`, "
           + "an accessor such as `.path()` or `.as_str()`, and a method that returns the same value in another form, "
           + "such as `.to_local_def_id()`; name the binding after the parameter the converted value fills. "
           + "A conversion's own parameter, such as the `value` of `From::from` or the `name` "
           + "of a newtype constructor such as `ThemeId::new(name)`, is never the target and never a second target: "
           + "follow the converted value to the parameter it fills. "
           + "A method that takes arguments or looks up another value (`target.local_upstream(root)`) "
           + "is no accessor: its result is another value. "
           + "A binding fills several parameters only when that same value fills them: "
           + "a value derived from it (`dir.join(\"config\")`) is another value, "
           + "and a later binding of the same name, as in a second loop, is another binding. "
           + "A call inside a macro's arguments counts, and an enum tuple variant wrapping the binding "
           + "(`Pane::App(id)`) passes through like a conversion. A binding of the same name declared "
           + "later in an inner block, such as a loop or closure body, would only shadow the renamed "
           + "binding; it is no collision unless that inner block also reads the renamed binding. "
           + "A parameter with a single-letter name, such as `x` and `y` in `Position::new(x, y)`, "
           + "gives no name to match: report no finding for it. "
           + "A binding placed as one element of an array or slice literal (`&[item]`) "
           + "does not fill the collection parameter: its name names one element. "
           + "The rule renames a binding that already exists: report no finding whose fix only adds a binding, "
           + "whether it names an inline expression, literal, array or field projection, "
           + "or adds a scoped alias that keeps the old name."]
          if any(_is_name_bindings_rule(pinned.rule_id) for pinned in texts) else []),
        *([
            "Judge file by file: take each file under **Files** in turn and judge it against every rule above, with that rule's listed sites "
            + "in it and its uncovered surface; read the uncovered instructions in the pinned text.",
            "Before judging a file, read its sibling files in the same module and its direct callers "
            + "(search the crate for its types and functions), so placement and ownership are judged against the code around it.",
            "Hold every distinct defect as its own finding. Never fold several defects into one crate-level finding, "
            + "and never stop at a file's first finding.",
            *(["For every file, name its type clusters (each type with the impls and functions that serve it) "
               + "and its test domains (groups of tests that exercise separate behaviour), then decide against "
               + "`when-to-split-a-module` whether the file should split, and hold a finding when it should. "
               + "Ask this of every file, also one where other rules already hold findings: moving or reordering "
               + "code under another rule does not answer whether the file should split. "
               + "A split finding names the split alone: each test, type or function that belongs with an owner "
               + "in another file is its own finding under the rule that places it, even when the split moves it."]
              if any(_is_when_to_split_rule(pinned.rule_id) for pinned in texts) else []),
            "A defect that spans files is held once, under the file that should change. A defect several rules name is held once, "
            + "under the rule it breaks most directly, naming the others in its text.",
            ("Record each file's verdict for every rule above as soon as that file has been judged against it, "
             + "with `record --path <file>`; the gate refuses this ticket while any file lacks one."
             if per_file_structure else "Record each rule's crate verdict only after every file has been judged against it."),
            *[f"Record `{rule}` once with `--path {ticket['crate']}` after reading the manifests." for rule in manifest_rules],
            *held_lines,
            *waived_lines,
        ] if ticket["kind"] == "structure" else []),
        *([
            "Judge window by window: take the files under **Files** in order, and each file's windows in order.",
            "For each window, read exactly that line range in full and judge it against every rule above, "
            + "line by line, giving its last line the same attention as its first.",
            "Start a file's first window with its module docs (the `//!` block and any comment before the first item); "
            + "judge them against every rule before any code.",
            *([
                "Two judges read this ticket, blind to each other: each judges every window of every file against every rule, "
                + "and neither reads the other's findings, board posts or edits until both have finished. Neither judge edits code while judging.",
                "Note each window's findings before opening the next window, each distinct defect as its own finding "
                + "(rule, path, line, text, kind, before and after); never stop at a window's first finding. "
                + "A judge holds no finding and records no cell: it lists its findings in its summary.",
                style_ledger.FINDING_REPLACEMENT_GUIDANCE,
            ] if two_judges else [
                "Hold that window's findings before opening the next window. Hold each distinct defect as its own finding; "
                + "never stop at a window's first finding.",
            ]),
            "A site that breaks more than one rule above is held under each rule it breaks, once per rule, "
            + "even when one change fixes both: each rule's cell records its own verdict.",
            *([
                "The unit director holds the union of both judges' findings, one finding per defect: a defect both judges hold is held once, "
                + "and a site that breaks more than one rule is held under each rule it breaks.",
                "A cell is recorded only after both judges have judged it: held when either judge holds a finding in it, "
                + "clean only when both judges call it clean.",
                "Once both judges have finished, the first judge applies the union's mechanical fixes.",
            ] if two_judges else [
                "Record a file's verdict for every rule only after its last window has been judged, "
                + "with `record --rule <rule> --path <file>` for each rule/file cell.",
            ]),
        ] if ticket["kind"] == "read" else []),
        "Product work wins. Skip reserved, unmerged or dirty files; follow the yielding procedure in ~/.claude/docs/style_production.md.",
        *(["Record each reserved, unmerged or dirty file that the finding needs outside this ticket. Use "
           + "`style_ledger.py held need --repo . --finding <finding id> --path <file>`.",
           "Yield each finding that needs a reserved, unmerged or dirty file. Use "
           + f"`style_ledger.py ticket yield --repo . --id {ticket_id} --finding <finding id>`.",
           "Add a required new file that the findings do not name. Use "
           + f"`style_plan.py widen --repo . --ticket {ticket_id} --files <new file> --reason <reason> --by <name>`.",
           "Read the updated ticket path list before you edit the new file."] if approved else []),
        (("Apply the approved findings. "
          + ("For each of these renames, find every use through the compiler, not a text search, and update each one "
             + "in other files: " + ", ".join(rename_pair_text(pair) for pair in dict.fromkeys(pairs)) + ". "
             + "Also update every comment and Markdown doc in the repo that means the "
             + "renamed item, and leave mentions of other items with the same name. "
             + "Change nothing else in those files. "
             if pairs else "")
          + ("Apply any other rename only in its own file; when other files use its old name, hold it. "
             if own_file_renames else "")
          + ("For a file rename, rename the file, then update its `mod` line and each path that names the module "
             + "in other files; change nothing else in those files, comments included. "
             if any(file_plans.values()) else "")
          + "Hold other findings: ") if approved else "Apply only mechanical fixes under ~/.claude/docs/style_production.md. Hold every other finding: ")
        + f"`style_ledger.py held add --ticket {ticket_id}` with the pinned rule blob, rule, site path, line and text, kind, before and after; "
        + "record that cell with `record --verdict held`. " + style_ledger.FINDING_REPLACEMENT_GUIDANCE,
        *mechanical_class_lines(),
        "Hold a finding only when the cited rule's text requires the change.",
        f'Record other ideas with `style_ledger.py candidate --ticket {ticket_id} --site <path>:<line> --idea "<one line>"`.',
        *record_lines,
        "On a crate or module cell of a Rust source file, a `clean`, `exception` or `held` verdict must have `--input-scope`.",
        "Use `--input-scope file` when the verdict rests on that file alone. It stays current when other files change.",
        "Use `--input-scope rule --reads <files>` when the verdict rests on other files; name each file you read for it. "
        + "Without `--reads`, the cell comes back after any change in its crate or module.",
        *[f"Blocked finding {finding.finding_id}: {finding.rename_disposition.reason} in {finding.path}. "
          + "Choose another name or decline the finding; a skipped rename is never built."
          for finding in held_findings if isinstance(finding.rename_disposition, OuterBindingBlocked | OuterBindingUnproved)],
        "", "**Files:**", *files, "", "**Workers:**", workers, "",
        "**Acceptance gate:**", "Run check, lint and the crate tests once through this ticket's verification runner:",
        f"`~/.claude/scripts/lib/py ~/.claude/scripts/style/style_plan.py verify --repo . --ticket {ticket_id}`",
        "Each invocation runs all three stages; verify.sh owns verification input identity.",
        f"`~/.claude/scripts/lib/py ~/.claude/scripts/style/style_plan.py gate --repo . --ticket {ticket_id}`",
        "Every ticket cell has a recorded verdict.", "",
    ])


def _waived_ticket_findings(ledger: style_ledger.Ledger, ticket: style_ledger.TicketRecord,
                            rule_paths: Mapping[str, Path],
                            findings: tuple[style_ledger.HeldFinding, ...]) -> tuple[style_ledger.HeldFinding, ...]:
    """Map waived sites with the ticket's pinned rules and repository layout."""
    if ticket["kind"] != "structure":
        return ()
    metadata = {rule: frontmatter(path) for rule, path in rule_paths.items()}
    manifest_rules = {rule for rule, fields in metadata.items()
                      if fields.get("tier") == ["D"] and fields.get("input_scope") == ["manifest"]}
    directories: tuple[str, ...] = ()
    if manifest_rules:
        from scripts.style import coverage_report

        directories = tuple(member.directory for member in coverage_report.workspace(ledger, ticket["base"]))
    cells = {(rule, path) for rule, path in ticket["cells"]}
    return tuple(finding for finding in findings
                 if isinstance(finding.state, style_ledger.Waived)
                 and (finding.rule, style_proposals.crate_for(directories, finding.path)
                     if finding.rule in manifest_rules else finding.path) in cells)


@dataclass(frozen=True)
class PhaseTextInputs:
    """What phase_text reads for one ticket besides the ticket row."""

    texts: tuple[style_ledger.PinnedRuleText, ...]
    held: tuple[style_ledger.HeldFinding, ...]
    file_windows: Mapping[str, tuple[ReadWindow, ...]]
    crate_targets: CrateTargets
    cells: tuple[style_ledger.ProposalCell, ...]
    waived: tuple[style_ledger.HeldFinding, ...]
    review: ReviewScope
    needs_by_finding: Mapping[str, tuple[str, ...]]


def _pin_rule_files(plan: Path, texts: tuple[style_ledger.PinnedRuleText, ...], *,
                    write: Callable[[Path, bytes], None]) -> dict[str, Path]:
    """Prepare each missing or changed rule file beside the plan."""
    rule_paths = {pinned.rule_id: plan.parent.parent / "rules" / (pinned.blob + ".md") for pinned in texts}
    for pinned in texts:
        path = rule_paths[pinned.rule_id]
        if not path.exists() or git_blob_id(path.read_bytes()) != pinned.blob:
            write(path, pinned.text)
    return rule_paths


def write_phase(ledger: style_ledger.Ledger, ticket: style_ledger.TicketRecord, plan: Path, text: str) -> None:
    texts = ledger.pinned_rule_texts(ticket["id"])
    ticket["base"] = ledger.ticket_base(ticket["id"])
    crate = PurePosixPath(ticket["crate"])
    manifest: dict[str, object] = tomllib.loads(git(ledger.repo, "show", f"{ticket['base']}:{crate / 'Cargo.toml'}"))
    if not isinstance(manifest.get("package"), dict):
        crate_targets = CrateTargets.NO_PACKAGE
    elif isinstance(manifest.get("lib"), dict) or git(
            ledger.repo, "ls-tree", "--name-only", ticket["base"], "--", str(crate / "src/lib.rs")).strip():
        crate_targets = CrateTargets.LIBRARY
    else:
        crate_targets = CrateTargets.BINARY_ONLY
    file_windows = ({path: read_windows(contents) for path, contents in
                     _read_phase_sources(ledger.repo, ticket["base"], ticket["files"]).items()}
                    if ticket["kind"] == "read" else {})
    findings = ledger.structure_phase_findings(ticket) if ticket["kind"] == "structure" else ()
    held = tuple(finding for finding in findings if not isinstance(finding.state, style_ledger.Waived))
    if ticket["kind"] == "proposal":
        held = ledger.named_held(ticket["finding_ids"])
    cells = ledger.proposal_cells(ticket["id"]) if ticket["kind"] == "proposal" else ()
    rule_paths = _pin_rule_files(plan, texts, write=atomic_write)
    waived = _waived_ticket_findings(ledger, ticket, rule_paths, findings)
    review = ticket_review_scope(ledger.repo, ticket, held) if ticket["kind"] == "proposal" else ReviewScope.PRODUCTION
    needs_by_finding = {identity: ledger.finding_needs(identity) for identity in ticket["finding_ids"]}
    _write_phase_text(ticket, plan, text, PhaseTextInputs(texts, held, file_windows, crate_targets, cells, waived,
                                                          review, needs_by_finding), write=atomic_write)


def _read_phase_sources(repo: Path, commit: str, paths: list[str]) -> dict[str, str]:
    """Read a read ticket's sources with one Git process."""
    if len(paths) > 1 and not any("\n" in path for path in paths):
        requests = "".join(f"{commit}:{path}\n" for path in paths).encode()
        try:
            replies = BytesIO(run_git(("git", "-C", str(repo), "cat-file", "--batch"), input=requests).stdout)
            batches = [read_batch_blob(replies) for _ in paths]
            if all(isinstance(blob, GitBlob) for blob in batches):
                return {path: blob.content.decode().replace("\r\n", "\n").replace("\r", "\n")
                        for path, blob in zip(paths, batches, strict=True) if isinstance(blob, GitBlob)}
        except (GitReadFailed, UnicodeDecodeError):
            pass
    return {path: git(repo, "show", f"{commit}:{path}") for path in paths}


def _phase_findings(ledger: style_ledger.Ledger, values: Iterable[object]) -> tuple[style_ledger.HeldFinding, ...]:
    """The ledger rows of the findings that a reply names, in reply order; each must have the reply's site."""
    named = [style_reader.json_object(value) for value in values]
    rows = {finding.finding_id: finding
            for finding in ledger.named_held(style_reader.json_text(value["finding_id"]) for value in named)}
    findings: list[style_ledger.HeldFinding] = []
    for value in named:
        finding = rows[style_reader.json_text(value["finding_id"])]
        site = (style_reader.json_text(value["path"]), style_reader.json_integer(value["line"]))
        if site != (finding.path, finding.line):
            raise style_next_adapter.StaleSelection(
                f"stale selection: finding {finding.finding_id} is at {finding.path}:{finding.line}, "
                + f"but cargo style read {site[0]}:{site[1]}")
        findings.append(finding)
    return tuple(findings)


def write_rust_phase(ledger: style_ledger.Ledger, ticket: style_ledger.TicketRecord, plan: Path, text: str,
                     phase: Mapping[str, object], *, write: Callable[[Path, bytes], None]) -> None:
    """Write the phase of a ticket that cargo style selected, from the phase data of its reply."""
    json_text, json_list, json_object = style_reader.json_text, style_reader.json_list, style_reader.json_object
    texts = ledger.pinned_rule_texts(ticket["id"])
    replied = [json_object(value) for value in json_list(phase["rule_texts"])]
    if [(pinned.rule_id, pinned.blob) for pinned in texts] != [(json_text(value["rule"]), json_text(value["blob"]))
                                                               for value in replied]:
        raise style_next_adapter.StaleSelection(f"stale selection: ticket {ticket['id']} pins other rule texts")
    ticket["base"] = ledger.ticket_base(ticket["id"])
    _ = _pin_rule_files(plan, texts, write=write)
    windows = {path: tuple(ReadWindow(style_reader.json_integer(json_object(window)["start"]),
                                      style_reader.json_integer(json_object(window)["end"]))
                           for window in json_list(values))
               for path, values in json_object(phase["read_windows"]).items()}
    cells = tuple(style_ledger.ProposalCell(json_text(json_object(cell)["rule"]), json_text(json_object(cell)["path"]))
                  for cell in json_list(phase["proposal_cells"]))
    needs = {identity: tuple(json_text(path) for path in json_list(paths))
             for identity, paths in json_object(phase["finding_needs"]).items()}
    _write_phase_text(ticket, plan, text, PhaseTextInputs(
        texts, _phase_findings(ledger, json_list(phase["held_findings"])), windows,
        CrateTargets(json_text(phase["crate_targets"])), cells,
        _phase_findings(ledger, json_list(phase["waived_findings"])),
        ReviewScope(json_text(phase["review_scope"])), needs), write=write)


def _write_phase_text(ticket: style_ledger.TicketRecord, plan: Path, text: str, inputs: PhaseTextInputs, *,
                      write: Callable[[Path, bytes], None]) -> None:
    phase = phase_text(ticket, inputs.texts, plan, delegation_context(text), inputs.held, inputs.file_windows,
                       inputs.crate_targets, inputs.cells, inputs.waived, inputs.review,
                       needs_by_finding=inputs.needs_by_finding)
    if any(match.group("id") == ticket["id"] and "status: todo" not in match.group(0).splitlines()[0]
           for match in PHASE.finditer(text)):
        return
    if any(match.group("id") == ticket["id"] for match in PHASE.finditer(text)):
        def restored_phase(match: re.Match[str]) -> str:
            if match.group("id") != ticket["id"]:
                return match.group(0)
            suffix = match.group(0)[len(match.group(0).rstrip()):]
            return phase.rstrip() + (suffix if "\n" in suffix else "\n")
        updated = PHASE.sub(restored_phase, text)
        if updated != text:
            write(plan, updated.encode())
        return
    heading = re.search(r"^## Phases\s*$", text, re.MULTILINE)
    if heading is None:
        raise style_ledger.LedgerError("plan lacks Phases heading")
    following = re.search(r"^## ", text[heading.end():], re.MULTILINE)
    end = heading.end() + following.start() if following else len(text)
    write(plan, (text[:end].rstrip() + "\n\n" + phase + text[end:]).encode())


PHASE = re.compile(r"(?ms)^### Phase \d+ — (?P<id>[^\s]+)[^\n]*(?:\n|\Z).*?(?=^### Phase |^## |\Z)")


def discard_finished(ledger: style_ledger.Ledger, text: str) -> tuple[str, tuple[str, ...]]:
    with closing(sqlite3.connect(ledger.database, timeout=style_ledger.BUSY_TIMEOUT_SECONDS)) as connection:
        states = dict(cast(list[tuple[str, str]], connection.execute("SELECT id,state FROM tickets").fetchall()))
    changes: list[str] = []
    def keep(match: re.Match[str]) -> str:
        ticket_id = match.group("id")
        state = states.get(ticket_id, "")
        if state in ("merged", "dropped"):
            changes.append(f"discarded {ticket_id}: {state}")
            return ""
        return match.group(0)
    return PHASE.sub(keep, text), tuple(changes)


@dataclass(frozen=True)
class NoAvailableWork:
    families: tuple[FamilyIdleReason, ...] = field(default=(), compare=False)


def made_before_decisions(ticket_id: str) -> str:
    """Why a proposal ticket with no finding ids cannot build, and what to do."""
    return f"{ticket_id}: made before decisions; drop it with style_ledger.py ticket drop, then run migrate"


def finding_edit_paths(ledger: style_ledger.Ledger, base: str, tip: str,
                       findings: tuple[style_ledger.HeldFinding, ...]) -> dict[str, tuple[str, ...]]:
    """Read edit paths at the ticket base and synced tip for a yield by finding."""
    edits = EditedFiles(ledger.repo, ledger, UnitBranchTip(base) if base else NoUnitBranch())
    edits.tip = tip
    edits.prepare(findings)
    return {finding.finding_id: edits.footprint(finding).files for finding in findings}


class EditedFiles:
    """The computed and recorded edit paths of each approved finding.

    Read computed paths once per refill at the synced tip and the unit base.
    Read the tip on first use.
    A file rename includes its own file, its new file and Rust files with module sites that `renamed_text` changes.
    Unreadable references count as edited.
    Uncertain `path` attributes also make the finding wait.
    A qualified rename includes its own file and Rust or Markdown files that hold the old name as a word.
    A restructure includes its own Rust file and files whose `mod` lines or `#[path]` strings declare it.
    Unreadable declarations count as edited.
    Each distinct declaration blob is scanned once per refill.
    A plain file-module path string that ends in another file's name does not declare the requested module file.
    This exclusion also applies inside inline modules.
    Other findings include their own file.
    Each `FootprintRole` keeps its own stored footprints.
    Append recorded need paths for every finding.
    Recorded needs also extend the gate's edit approval.
    """

    def __init__(self, repo: Path, ledger: style_ledger.Ledger, base: UnitBase,
                 role: FootprintRole = FootprintRole.UNIT) -> None:
        self.repo: Path = repo
        self.ledger: style_ledger.Ledger = ledger
        self.base: UnitBase = base
        self.role: FootprintRole = role
        self.tip: str | None = None
        # The blob of each named path at each commit, and the text of each blob.
        self.blobs: dict[tuple[str, str], str] = {}
        self.texts: dict[str, str] = {}
        # The renamed_text of each file rename in each file that names its old module.
        self.readings: dict[FileRename, tuple[tuple[str, ModuleSiteReading | NoRenamedText | UncertainModulePath], ...]] = {}
        # The file moves of prepared findings with no saved footprint; the first module reading reads them all.
        self.pending: dict[FileRename, None] = {}
        self.declarations: dict[str, ModuleDeclarations | UnreadableDeclarationText] = {}
        self.edited: dict[str, tuple[str, ...]] = {}
        self.named: dict[str, tuple[tuple[str, str], ...]] = {}
        self.footprints: dict[str, FindingFootprint] = {}
        self.required_blobs: set[str] = set()

    @cached_property
    def root_inputs(self) -> tuple[tuple[str, bool, bool, str], ...]:
        """Observe local root files and library names at the existing footprint stage."""
        return tuple((folder, (self.repo / folder / "lib.rs").is_file(),
                      (self.repo / folder / "main.rs").is_file(), encode_proof(crate_library(self.repo, PurePosixPath(folder))))
                     for folder in self.ledger.footprint_roots(self.commits()))

    def prepare(self, findings: Iterable[style_ledger.HeldFinding]) -> None:
        """Load the saved footprint of each finding. Keep the file moves of the others, so that `module_readings` reads
        each declaring file once for all of them."""
        self.ledger.prepare_finding_footprints()
        for finding in findings:
            if finding.finding_id in self.footprints:
                continue
            stored = self.ledger.stored_finding_footprint(finding, *self._footprint_view(finding))
            if isinstance(stored, FindingFootprint):
                self.footprints[finding.finding_id] = stored
            else:
                for move in approved_renames.stated_file_renames(finding.kind, finding.path, finding.after, before=finding.before):
                    if move not in self.readings:
                        self.pending[move] = None

    def _source_reads(self, finding: style_ledger.HeldFinding) -> bool:
        return (bool(approved_renames.stated_file_renames(finding.kind, finding.path, finding.after, before=finding.before))
                or isinstance(approved_rename(finding.kind, finding.before, finding.after), ApprovedRename)
                or approved_renames.edits_module_owners(finding.kind, finding.path, finding.after))

    def _footprint_view(self, finding: style_ledger.HeldFinding) -> tuple[str, object]:
        """The stored footprint view of finding and the inputs its identity holds."""
        if not self._source_reads(finding):
            return "recorded", ()
        view = f"synced-and-{self.role.value}" if isinstance(self.base, UnitBranchTip) else "synced"
        moves = approved_renames.stated_file_renames(finding.kind, finding.path, finding.after, before=finding.before)
        return view, (self.commits(), self.root_inputs, tuple((move.old, move.new) for move in moves),
                      self._split_edit_paths(finding))

    def _split_edit_paths(self, finding: style_ledger.HeldFinding) -> tuple[str, ...]:
        if finding.kind != "restructure":
            return ()
        base = self.base.commit if isinstance(self.base, UnitBranchTip) else self.commits()[0]
        return self.ledger.split_destinations(finding, base).paths

    def footprint(self, finding: style_ledger.HeldFinding) -> FindingFootprint:
        if finding.finding_id not in self.footprints:
            if not self.footprints:
                self.ledger.prepare_finding_footprints()
            moves = approved_renames.stated_file_renames(finding.kind, finding.path, finding.after, before=finding.before)
            source_reads = self._source_reads(finding)
            def calculate() -> FindingFootprint:
                self.required_blobs = set()
                files = self._computed_files(finding)
                uncertain = tuple(dict.fromkeys(path for move in moves for path, renamed in self.module_readings(move)
                                                if isinstance(renamed, UncertainModulePath)))
                if source_reads:
                    self.ledger.record_finding_sources(self.commits(), tuple(self.required_blobs))
                return FindingFootprint(files, uncertain)
            self.footprints[finding.finding_id] = self.ledger.finding_footprint(
                finding, *self._footprint_view(finding), calculate)
        return self.footprints[finding.finding_id]

    def of(self, finding: style_ledger.HeldFinding) -> tuple[str, ...]:
        """Return computed files first, then recorded need paths, without duplicates."""
        return self.footprint(finding).files

    def _computed_files(self, finding: style_ledger.HeldFinding) -> tuple[str, ...]:
        if finding.finding_id in self.edited:
            return self.edited[finding.finding_id]
        moves = approved_renames.stated_file_renames(finding.kind, finding.path, finding.after, before=finding.before)
        pair = approved_rename(finding.kind, finding.before, finding.after)
        if moves:
            edited = (path for move in moves for path, renamed in self.module_readings(move)
                      if not isinstance(renamed, ModuleSiteReading) or renamed.module_sites)
            computed = (finding.path, *(path for move in moves for path in (move.old, move.new)), *edited)
        elif isinstance(pair, ApprovedRename):
            named_files = (path for commit in self.commits()
                           for path in self.ledger.files_naming(commit, pair.old, ("*.rs", "*.md")) if path != finding.path)
            computed = (finding.path, *named_files)
        elif approved_renames.edits_module_owners(finding.kind, finding.path, finding.after):
            owners = (path for path, blob in self.declaring_versions(module_name(finding.path))
                      if path != finding.path and declares_module(self.repo, path, self.declaration_text(blob), finding.path,
                                                                 folders=self.ledger.crate_root_folders))
            computed = (finding.path, *owners, *self._split_edit_paths(finding))
        else:
            computed = (finding.path,)
        self.edited[finding.finding_id] = tuple(dict.fromkeys((*computed, *self.ledger.finding_needs(finding.finding_id))))
        return self.edited[finding.finding_id]

    def declaration_text(self, blob: str) -> ModuleDeclarations | UnreadableDeclarationText:
        """Keep one declaration scan for each blob read during this refill."""
        self.required_blobs.add(blob)
        if self.ledger.reader_source == style_config.ReaderSource.RUST:
            if blob not in self.ledger.reader_module_declarations:
                try:
                    self.ledger.reader_module_declarations[blob] = reader_module_declaration_text(self.ledger.blob_facts(blob))
                except style_reader.ReaderError as error:
                    raise style_ledger.CheckCouldNotRun(str(error)) from error
            return self.ledger.reader_module_declarations[blob]
        if blob not in self.declarations:
            self.declarations[blob] = self.ledger.finding_source_fact(
                "footprint_modules", blob, lambda: module_declaration_text(self.texts[blob]),
                lambda source: cast(ModuleDeclarations | UnreadableDeclarationText,
                                    decode_proof(source, proof_types(globals(), vars(approved_renames)))))
        return self.declarations[blob]

    def uncertain(self, finding: style_ledger.HeldFinding) -> tuple[str, ...]:
        """Return source paths whose module attributes remain uncertain."""
        return self.footprint(finding).uncertain

    def of_ticket(self, ticket: style_ledger.TicketRecord) -> tuple[str, ...]:
        """The ticket's files, and for a proposal ticket its widened paths and each file its findings' changes edit."""
        origin = self.ledger.ticket_origin(ticket["id"])
        if isinstance(origin, style_ledger.SelectedByCoverage):
            return tuple(ticket["files"])
        return (*ticket["files"], *origin.widened, *(path for finding in self.ticket_findings(origin)
                                                     for path in self.of(finding)))

    def uncertain_of_ticket(self, ticket: style_ledger.TicketRecord) -> tuple[str, ...]:
        """The `uncertain` files of each finding of a proposal ticket; none for a coverage ticket."""
        origin = self.ledger.ticket_origin(ticket["id"])
        if isinstance(origin, style_ledger.SelectedByCoverage):
            return ()
        return tuple(path for finding in self.ticket_findings(origin) for path in self.uncertain(finding))

    def ticket_findings(self, origin: style_ledger.ApprovedProposal) -> tuple[style_ledger.HeldFinding, ...]:
        return self.ledger.named_held(origin.finding_ids)

    def commits(self) -> tuple[str, ...]:
        """The synced tip, read once, and the unit base when it is another commit."""
        if self.tip is None:
            self.tip = synced_tip(self.ledger)
        if isinstance(self.base, UnitBranchTip) and self.base.commit != self.tip:
            return (self.tip, self.base.commit)
        return (self.tip,)

    def naming(self, name: str) -> tuple[tuple[str, str], ...]:
        """Each Rust file that holds name as a word at either commit, with its text there, read by one batch. A path
        with the same blob at both commits is listed once."""
        return tuple((path, self.texts[blob]) for path, blob in self.named_versions(name))

    def named_versions(self, name: str) -> tuple[tuple[str, str], ...]:
        """Read candidate blobs and keep each distinct path and blob pair."""
        if name not in self.named:
            named = {commit: self.ledger.files_naming(commit, name) for commit in self.commits()}
            self.read(named)
            self.named[name] = tuple(dict.fromkeys((path, self.blobs[commit, path])
                                                  for commit, paths in named.items() for path in paths))
        else:
            for commit in self.commits():
                _ = self.ledger.files_naming(commit, name)
        self.required_blobs.update(blob for _, blob in self.named[name])
        return self.named[name]

    def declaring(self, name: str) -> tuple[tuple[str, str], ...]:
        """Each Rust file at either commit that may declare a module named name, with its text there: one that holds
        name as a word, or a `path` string the scan cannot read with certainty (`UNREAD_PATH_STRING`), which no grep
        for the name finds."""
        return tuple(dict.fromkeys((path, self.texts[blob]) for path, blob in self.declaring_versions(name)))

    def declaring_versions(self, name: str) -> tuple[tuple[str, str], ...]:
        """The path and blob of each candidate module-declaring file at either commit."""
        _ = self.named_versions("path")
        return tuple(dict.fromkeys((*self.named_versions(name), *self.unread_path_versions)))

    @cached_property
    def unread_path_versions(self) -> tuple[tuple[str, str], ...]:
        """Find unreadable path strings once for each blob that the ledger's readers see."""
        searched = self.ledger.unread_path_blobs
        versions = self.named_versions("path")
        for _, blob in versions:
            if blob not in searched:
                searched[blob] = UNREAD_PATH_STRING.search(self.texts[blob]) is not None
        return tuple(entry for entry in versions if searched[entry[1]])

    def read(self, named: Mapping[str, tuple[str, ...]]) -> None:
        """Find the blob of each path at its commit by one `git ls-tree` for each commit, then read each blob not read
        yet by one `git cat-file --batch`."""
        unread: dict[str, str] = {}
        for commit, paths in named.items():
            unlisted = [path for path in paths if (commit, path) not in self.blobs]
            if not unlisted:
                continue
            # Each entry reads `<mode> blob <oid>\t<path>`.
            for entry in git(self.repo, "ls-tree", "-z", commit, "--", *unlisted).split("\0"):
                if entry:
                    info, path = entry.split("\t", 1)
                    self.blobs[commit, path] = info.split()[2]
            if missing := sorted(path for path in unlisted if (commit, path) not in self.blobs):
                raise style_ledger.CheckCouldNotRun(f"git ls-tree {commit}: no blob for {', '.join(missing)}")
            for path in unlisted:
                blob = self.blobs[commit, path]
                if blob not in self.texts and blob not in unread.values():
                    unread[f"{commit}:{path}"] = blob
        for label, content in style_ledger.blob_contents(self.repo, unread):
            self.texts[unread[label]] = content.decode(errors="replace")

    def module_readings(self, moved: FileRename) -> tuple[tuple[str, ModuleSiteReading | NoRenamedText | UncertainModulePath], ...]:
        """`module_site_readings` of moved in each Rust file at either commit that `declaring` gives for its old stem, the
        renamed file included, kept for the refill. The first reading also reads the `pending` moves, so each file version
        is tokenized once for all of them.

        A file outside the crate's root folder names the module only through the library's name or a `path` attribute
        that names the old file, so a text that holds neither name, and no `path` string the scan cannot read, is not
        scanned.
        """
        if moved not in self.readings:
            # The other moves' reads are not this finding's sources.
            required = set(self.required_blobs)
            self._read_module_sites((moved, *(other for other in self.pending if other not in self.readings)))
            self.pending.clear()
            self.required_blobs = required
        _ = self.declaring_versions(moved.old_stem)
        return self.readings[moved]

    def _read_module_sites(self, moves: tuple[FileRename, ...]) -> None:
        """Read the tokens of each declaring file once, for every move whose old stem the file may declare."""
        declaring = {moved: self._declaring_files(moved) for moved in moves}
        movers: dict[tuple[str, str], list[FileRename]] = defaultdict(list)
        for moved, files in declaring.items():
            for file in files:
                movers[file].append(moved)
        if self.ledger.reader_source == style_config.ReaderSource.RUST:
            readings = self._reader_module_sites(movers)
        else:
            readings = {(path, text): dict(zip(file_moves, module_site_readings(
                        self.repo, path, text, tuple(file_moves), folders=self.ledger.crate_root_folders), strict=True))
                        for (path, text), file_moves in movers.items()}
        for moved, files in declaring.items():
            self.readings[moved] = tuple((file[0], readings[file][moved]) for file in files)

    def _reader_module_sites(self, movers: Mapping[tuple[str, str], list[FileRename]]
                             ) -> dict[tuple[str, str], dict[FileRename, ModuleSiteReading | NoRenamedText | UncertainModulePath]]:
        """Read every required module query in one request without saved blob facts."""
        blobs = {text: blob for blob, text in self.texts.items()}
        queries: list[style_reader.ModuleQuery] = []
        requested: dict[tuple[str, str], tuple[FileRename, ...]] = {}
        readings: dict[tuple[str, str], dict[FileRename, ModuleSiteReading | NoRenamedText | UncertainModulePath]] = {}
        for (path, text), moves in movers.items():
            selected: list[FileRename] = []
            contexts: list[style_reader.ModuleMove] = []
            readings[path, text] = {}
            for moved in moves:
                root = crate_root(self.repo, moved.old, folders=self.ledger.crate_root_folders)
                if isinstance(root, NoCrateRoot):
                    readings[path, text][moved] = NoRenamedText()
                    continue
                module = style_footprint.crate_module(moved.old, root)
                if isinstance(module, style_footprint.OutsideCrate):
                    readings[path, text][moved] = NoRenamedText()
                    continue
                library = crate_library(self.repo, root)
                contexts.append(style_reader.ModuleMove(
                    moved.old, moved.new, style_footprint.crate_module(path, root), module[:-1],
                    library.name if isinstance(library, Library) else style_reader.NoCrateLibrary()))
                selected.append(moved)
            if contexts:
                query = style_reader.ModuleQuery(blobs[text], path, tuple(contexts))
                queries.append(query)
                requested[query.blob, query.path] = tuple(selected)
        if queries:
            try:
                answers = style_reader.read_module_sites(self.repo, queries)
            except style_reader.ReaderError as error:
                raise style_ledger.CheckCouldNotRun(str(error)) from error
            for (blob, path), answer in answers.items():
                text = self.texts[blob]
                requested_moves = requested[blob, path]
                values = (tuple(style_reader.ModuleSiteRefusal.NO_RENAMED_TEXT for _ in requested_moves)
                          if isinstance(answer, style_reader.UnreadableFact) else answer)
                for moved, value in zip(requested_moves, values, strict=True):
                    readings[path, text][moved] = (
                        ModuleSiteReading(value) if isinstance(value, bool) else
                        UncertainModulePath() if value == style_reader.ModuleSiteRefusal.UNCERTAIN_MODULE_PATH else NoRenamedText())
        return readings

    def _declaring_files(self, moved: FileRename) -> tuple[tuple[str, str], ...]:
        root = crate_root(self.repo, moved.old, folders=self.ledger.crate_root_folders)
        library = crate_library(self.repo, root) if isinstance(root, PurePosixPath) else NoLibrary()
        return tuple((path, text) for path, text in self.declaring(moved.old_stem)
                     if not (isinstance(root, PurePosixPath)
                             and isinstance(style_footprint.crate_module(path, root), style_footprint.OutsideCrate)
                             and PurePosixPath(moved.old).name not in text
                             and not (isinstance(library, Library) and library.name in text)
                             and not UNREAD_PATH_STRING.search(text)))


def _unbuilt_findings(ledger: style_ledger.Ledger, issue: Path) -> tuple[style_ledger.HeldFinding, ...]:
    """The decision's filed findings that no build ticket holds."""
    return tuple(finding for finding in ledger.proposal_findings(issue)
                 if isinstance(finding.state, style_ledger.Filed) and isinstance(finding.build_ticket, style_ledger.NoBuildTicket))


def _rank_waits(ledger: style_ledger.Ledger, ticket: style_ledger.TicketRecord, family: rules.Family,
                waits: Mapping[str, style_proposals.RankWait], scopes: Mapping[rules.Family, PilotScope], tip: str) -> tuple[str, ...]:
    """Why the family rank holds a queued ticket: each file with open higher-rank work, and each finding judged at an
    older file where a family ranked above has a unit."""
    exemptions = style_proposals.RankExemptions(ledger, tip)
    findings = ledger.named_held(ticket["finding_ids"])
    if any(not isinstance(finding.state, style_ledger.Filed) for finding in findings):
        return ("a queued finding is no longer filed",)
    held = tuple(f"{path} has open {waits[path].higher} work" for path in ticket["files"] if path in waits
                 and (not findings or any(f.path == path and not exemptions.allows(f, family) for f in findings)))
    if not ticket["finding_ids"] or not style_proposals.ranked_below_unit(family, ticket["crate"], scopes):
        return held
    return held + tuple(f"{finding.finding_id} {finding.path} changed since it was judged"
                        for finding in findings
                        if not style_proposals.judged_at_current_file(ledger, finding, tip))


@dataclass(frozen=True)
class NoCheckpointBlock:
    """No waiting checkpoint blocks this selection."""


_NO_CHECKPOINT_BLOCK = NoCheckpointBlock()


@dataclass(frozen=True)
class WaitingCheckpoint:
    ticket_id: str
    commit: str
    files: frozenset[str]
    crates: tuple[str, ...]

    def protected(self, files: frozenset[str]) -> frozenset[str]:
        return style_ledger.protected_ticket_files(files, self.crates)

    def check(self, files: tuple[str, ...]) -> WaitingForMerge | NoCheckpointBlock:
        if not files:
            raise style_ledger.LedgerError("empty selected footprint")
        selected = frozenset(files)
        # Build inputs protect source work, but two source tickets do not edit their shared Cargo.lock.
        overlap = (self.files & self.protected(selected)) | (selected & self.protected(self.files))
        if overlap:
            return WaitingForMerge(self.ticket_id, self.commit, "overlap: " + ", ".join(sorted(overlap)))
        return NoCheckpointBlock()


@dataclass(frozen=True)
class OpenTicketFootprints(WaitingCheckpoint):
    peers: tuple[WaitingCheckpoint, ...] = ()

    @override
    def check(self, files: tuple[str, ...]) -> WaitingForMerge | NoCheckpointBlock:
        for peer in self.peers:
            result = peer.check(files)
            if isinstance(result, WaitingForMerge):
                return result
        return NoCheckpointBlock()


def waiting_checkpoint(ledger: style_ledger.Ledger, ticket: style_ledger.TicketRecord,
                       branch: str, *, concurrent: bool = False) -> WaitingCheckpoint:
    revision = ticket["checkpoint"] or branch
    checkpoint = git(ledger.repo, "rev-parse", "--verify", f"{revision}^{{commit}}").strip()
    base = unit_base(ledger.repo, branch)
    if not isinstance(base, UnitBranchTip):
        raise style_ledger.LedgerError("unit branch has no tip")
    if (not concurrent and base.commit != checkpoint) or subprocess.run(["git", "-C", str(ledger.repo), "merge-base", "--is-ancestor", checkpoint, base.commit],
                                                       capture_output=True, check=False).returncode != 0:
        raise style_ledger.LedgerError("unit branch is not at the waiting checkpoint")
    if not ticket["base"]:
        raise style_ledger.LedgerError("waiting base footprint cannot be proved")
    edits = EditedFiles(ledger.repo, ledger, UnitBranchTip(checkpoint), FootprintRole.CHECKPOINT)
    commits = edits.commits()
    if ticket["kind"] == "proposal":
        files = ledger.pipeline_footprint(ticket, frozenset((*commits, ticket["base"])))
    else:
        files = frozenset(edits.of_ticket(ticket))
    if not files:
        raise style_ledger.LedgerError("empty waiting footprint")
    from scripts.style import coverage_report

    crates = tuple(sorted({member.directory for commit in commits
                           for member in coverage_report.workspace(ledger, commit)}, key=lambda path: (-len(path), path)))
    work = WaitingCheckpoint(ticket["id"], checkpoint, files, crates)
    _ = work.protected(files)
    return work


def edits_at_main(ledger: style_ledger.Ledger, changes: MainChanges | UnknownMainChanges) -> EditedFiles | None:
    """The footprint reader at main's pushed tip when main changed paths. A selection passes one reader to each
    `checkpoint_selection` and `ticket_sync_wait`, so each declaring file is tokenized once."""
    if isinstance(changes, MainChanges) and changes.paths:
        return EditedFiles(ledger.repo, ledger, UnitBranchTip(changes.pushed_tip), FootprintRole.MAIN)
    return None


def checkpoint_selection(work: WaitingCheckpoint | NoCheckpointBlock, ledger: style_ledger.Ledger,
                         changes: MainChanges | UnknownMainChanges, files: tuple[str, ...],
                         findings: tuple[style_ledger.HeldFinding, ...] = (),
                         main_edits: EditedFiles | None = None) -> WaitingForMerge | NoCheckpointBlock:
    """A merge wait for the files, and for the files at main of the findings; a call without main_edits reads its own."""
    if isinstance(work, NoCheckpointBlock):
        return work
    if isinstance(changes, MainChanges) and changes.paths and findings:
        edits = main_edits or EditedFiles(ledger.repo, ledger, UnitBranchTip(changes.pushed_tip), FootprintRole.MAIN)
        if any(edits.uncertain(finding) for finding in findings):
            return WaitingForMerge(work.ticket_id, work.commit, "footprint unknown: selected footprint at main is uncertain")
        files = (*files, *(path for finding in findings for path in edits.of(finding)))
    return work.check(files)


@dataclass(frozen=True)
class BuildableDecision:
    """Approved findings that passed refill's shared source, rank, ownership and sync gates in one crate."""

    issue: Path
    definition: rules.Rule
    crate: str
    findings: tuple[style_ledger.HeldFinding, ...]


def decision_limits(decisions: tuple[BuildableDecision, ...]) -> BatchLimits:
    mechanical = {name for entry in mechanical_classes.classes() for name in entry.rules}
    return (_STRUCTURE_LIMITS if any(
        style_proposals.proposal_kind(finding, decision.definition) == "restructure"
        and PurePosixPath(decision.definition.rule_id.partition(":")[2]).stem not in mechanical
        for decision in decisions for finding in decision.findings) else _READ_LIMITS)


@dataclass(frozen=True)
class DecisionBatch:
    """One crate's approved findings selected under the file and line caps."""

    primary: Path
    crate: str
    files: tuple[str, ...]
    findings: tuple[style_ledger.HeldFinding, ...]
    decisions: tuple[Path, ...]


def fill_decision_batch(repo: Path, tip: str, candidates: tuple[BuildableDecision, ...],
                        family: rules.Family, *,
                        ledger: style_ledger.Ledger | UnstoredLineCounts = _UNSTORED_LINE_COUNTS) -> DecisionBatch:
    """Fill one rule and crate, then add same-family findings on its selected files."""
    first = candidates[0]
    primary = tuple(candidate for candidate in candidates
                    if candidate.crate == first.crate and candidate.definition.rule_id == first.definition.rule_id)
    primary_files = tuple(sorted({finding.path for candidate in primary for finding in candidate.findings}))
    lengths = source_line_counts(repo, tip, primary_files, ledger)
    selected: list[BuildableDecision] = []

    def admit(candidate: BuildableDecision, finding: style_ledger.HeldFinding) -> None:
        proposed = (*selected, replace(candidate, findings=(finding,)))
        paths = {member.path for decision in proposed for member in decision.findings}
        limits = decision_limits(proposed)
        # The existing oversized-first-file exception never permits a second file.
        if len(paths) == 1 or (len(paths) <= limits.files and sum(lengths[path] for path in paths) <= limits.lines):
            selected.append(proposed[-1])

    for path in primary_files:
        for candidate in primary:
            for finding in candidate.findings:
                if finding.path == path:
                    admit(candidate, finding)
    files = {finding.path for decision in selected for finding in decision.findings}
    # Secondary findings cannot evict primary findings or introduce files. Refused findings stay unclaimed.
    for candidate in candidates:
        if (candidate.crate == first.crate and candidate.definition.family == family
                and candidate.definition.rule_id != first.definition.rule_id):
            for finding in candidate.findings:
                if finding.path in files:
                    admit(candidate, finding)
    selected_findings = tuple({finding.finding_id: finding for candidate in selected
                               for finding in candidate.findings}.values())
    decisions = tuple(dict.fromkeys(candidate.issue for candidate in selected))
    return DecisionBatch(decisions[0], first.crate, tuple(sorted({finding.path for finding in selected_findings})),
                         selected_findings, decisions)


def catalog_definition(definitions: Mapping[str, rules.Rule], rule: str) -> rules.Rule | None:
    """Return the catalog definition for a decision or finding rule."""
    return definitions.get(style_ledger.base_rule(rule))


def structure_blocked_files(ledger: style_ledger.Ledger, cells: tuple[style_ledger.Cell, ...]) -> frozenset[str]:
    """Find the files that pending or open structure work holds."""
    with closing(sqlite3.connect(ledger.database, timeout=style_ledger.BUSY_TIMEOUT_SECONDS)) as connection:
        rows = cast(list[tuple[str]], connection.execute(
            "SELECT id FROM tickets WHERE kind='structure' AND state IN ('queued','assigned','checkpointed')",
        ).fetchall())
    paths = {str(PurePosixPath(cell.crate) / "Cargo.toml") if cell.path == cell.crate else cell.path
             for cell in cells if cell.tier == "D" and cell.state != "current"}
    for (ticket_id,) in rows:
        paths.update(ledger.pipeline_footprint(ledger.ticket_get(ticket_id), frozenset()))
    return frozenset(paths)


def _select_phase(
    ledger: style_ledger.Ledger, unit: str, branch: str, plan: Path, repo: Path,
    doc: Path, text: str, scope: PilotScope, busy: BusyFiles, first_files: frozenset[str],
    definitions: Mapping[str, rules.Rule],
    changes: MainChanges | UnknownMainChanges,
    predecessor: WaitingCheckpoint | NoCheckpointBlock = _NO_CHECKPOINT_BLOCK,
    *, family: rules.Family, families: tuple[rules.Family, ...] = (),
) -> PhaseWritten | NoAvailableWork | WaitingForStructure | MergeStyleBranchFirst | UnitNeedsSyncedTip | WaitingForSync | WaitingForMerge:
    with ledger.finding_reads():
        return _select_observed_phase(
            ledger, unit, branch, plan, repo, doc, text, scope, busy, first_files, definitions, changes, predecessor,
            family=family, families=families, context=RefillContext(ledger))


def _select_observed_phase(
    ledger: style_ledger.Ledger, unit: str, branch: str, plan: Path, repo: Path,
    doc: Path, text: str, scope: PilotScope, busy: BusyFiles, first_files: frozenset[str],
    definitions: Mapping[str, rules.Rule],
    changes: MainChanges | UnknownMainChanges,
    predecessor: WaitingCheckpoint | NoCheckpointBlock = _NO_CHECKPOINT_BLOCK,
    *, family: rules.Family, context: RefillContext, families: tuple[rules.Family, ...] = (),
) -> PhaseWritten | NoAvailableWork | WaitingForStructure | MergeStyleBranchFirst | UnitNeedsSyncedTip | WaitingForSync | WaitingForMerge:
    families = families or (family,)
    queued: list[style_ledger.TicketRecord] = []
    for ticket in ledger.queued_tickets(unit):
        if ticket["family"] not in families:
            continue
        if ticket["kind"] == "proposal" and not ticket["finding_ids"]:
            print("waiting " + made_before_decisions(ticket["id"]))
        else:
            queued.append(ticket)
    try:
        folder = style_config.proposals_folder(doc)
    except Refusal:
        decisions: tuple[Issue, ...] = ()
    else:
        decisions = tuple(issue for issue in _refill_decisions(folder, ledger.unit_name(unit))
                          if (definition := catalog_definition(definitions, issue.value("style_rule"))) is not None
                          and definition.family in families)
    def decision_members(issue: Path) -> tuple[style_ledger.HeldFinding, ...]:
        definition = catalog_definition(definitions, frontmatter(issue).get("style_rule", [""])[0])
        if definition is None or definition.family not in families:
            return ()
        return tuple(finding for finding in _unbuilt_findings(ledger, issue)
                     if (member_rule := catalog_definition(definitions, finding.rule)) is not None
                     and member_rule.family == definition.family)

    unbuilt = {issue.path: decision_members(issue.path) for issue in decisions
               if catalog_definition(definitions, issue.value("style_rule")) is not None}
    base = unit_base(repo, branch)
    edits = EditedFiles(repo, ledger, base)
    tip = synced_tip(ledger)
    if isinstance(base, UnitBranchTip):
        ancestry = subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", tip, base.commit],
            capture_output=True, text=True, check=False,
        )
        if ancestry.returncode == 1:
            branch = synced_style_branch(ledger)
            if not branch:
                return WaitingForSync(len(ledger.unclassified_rules()))
            pushed = style_ledger.pushed_branch_point_tip(repo, branch)
            available = subprocess.run(
                ["git", "-C", str(repo), "merge-base", "--is-ancestor", tip, pushed],
                capture_output=True, text=True, check=False,
            )
            if available.returncode == 0:
                return UnitNeedsSyncedTip(base.commit, tip)
            if available.returncode == 1:
                return WaitingForSync(len(ledger.unclassified_rules()))
            raise style_ledger.CheckCouldNotRun(available.stderr.strip() or "git merge-base --is-ancestor failed")
        if ancestry.returncode:
            raise style_ledger.CheckCouldNotRun(ancestry.stderr.strip() or "git merge-base --is-ancestor failed")
    cells = tuple(ledger.cells())
    scopes = family_pilot_scopes(doc, repo)
    ranked_work = style_proposals.ranked_work(ledger, cells, scopes)
    waits = ranked_work.waits(family)
    exemptions = style_proposals.RankExemptions(ledger, tip)
    directories = style_proposals.workspace_directories(ledger) if decisions else ()
    unsynced = unsynced_changes(repo, base, tip)
    candidates_from_decisions: list[BuildableDecision] = []
    decision_wait: WaitingForMerge | WaitingForSync | NoAvailableWork = NoAvailableWork()
    closed = False
    sites = style_proposals.MovedSites(ledger, tip)
    # The declaration step runs once for the proposals folder that holds every decision, before the loop, so a finding
    # whose declaration moved tickets at its new file, a rename whose new name is declared is built, and one whose
    # declaration is gone waits for a person or is withdrawn with its file. Each refresh keeps the parent its decision
    # names, and the step renumbers after its own closes.
    following = {finding.finding_id: finding for findings in unbuilt.values() for finding in findings}
    following.update({finding.finding_id: finding for ticket in queued
                      for finding in ledger.named_held(ticket["finding_ids"])})
    follow = (style_proposals.run_follow(style_proposals.decision_writer(
                  ledger, next(finding.state.proposal.parent for finding in following.values()
                               if isinstance(finding.state, style_ledger.Filed)), ""), following.values(), dry_run=False)
              if any(isinstance(finding.state, style_ledger.Filed) for finding in following.values())
              else style_proposals.FollowRun(style_ledger.DeclarationReading(tip, ()), (), ()))
    outcomes = {outcome.finding.finding_id: outcome for outcome in follow.reading.outcomes}
    # Read followed locations once for both scheduling and the decision loop.
    decision_findings = {issue: decision_members(issue) for issue in unbuilt}
    pending_decision_files = frozenset(finding.path for findings in decision_findings.values() for finding in findings)
    has_build_work = bool(pending_decision_files) or any(ticket["kind"] == "proposal" for ticket in queued)
    structure_files: frozenset[str] = (structure_blocked_files(ledger, context.eligible_cells(cells, definitions))
                                       if has_build_work else frozenset())
    build_turn = has_build_work and ledger.last_issued_ticket_kind(unit) == "structure"
    blocking_counts = blocked_cell_counts(cells, scopes)
    queued.sort(key=lambda ticket: work_order(ticket["kind"], cast(rules.Family, ticket["family"]), ticket["crate"], blocking_counts))
    coverage_families: tuple[rules.Family, ...] = tuple(
        owned for owned in families if owned == "modules"
        or (queued and queued[0]["kind"] != "structure"
            and family_rank(owned) < family_rank(cast(rules.Family, queued[0]["family"]))))
    coverage = (ranked_candidates(repo, ledger, busy, coverage_families, scope, scopes, base, first_files, definitions, cells, context=context)
                if not build_turn and queued and coverage_families else ())
    # On a build turn, all candidates have priority over the first wait in selection order.
    saved_waits: list[WaitingForMerge | WaitingForSync] = []
    refused_tickets: set[str] = set()

    def skip_refused_ticket(ticket_id: str, reason: str) -> None:
        ledger.skip_refused_ticket(ticket_id, reason)
        refused_tickets.add(ticket_id)

    def assign_for_refill(ticket_id: str) -> bool:
        if ledger.assign_refill_ticket(ticket_id, branch) is None:
            return True
        refused_tickets.add(ticket_id)
        return False

    def wait_for_destination(ticket: style_ledger.TicketRecord) -> bool:
        try:
            _ = ledger.check_assignment_paths(ticket)
        except style_ledger.TicketPathOverlap as error:
            print(f"waiting {ticket['id']}: {error}")
            return True
        except style_ledger.TicketReservationRefused as error:
            skip_refused_ticket(ticket["id"], str(error))
            return True
        return False

    def take_queued(tickets: tuple[style_ledger.TicketRecord, ...]) -> (
            PhaseWritten | WaitingForMerge | WaitingForSync | NoAvailableWork):
        for ticket in tickets:
            if ticket["id"] in refused_tickets:
                continue
            ticket_family = cast(rules.Family, ticket["family"])
            in_scope = crate_in_scope(scope, ticket["crate"])
            # A file rename whose edit the gate cannot prove is dropped, and its finding waits on the decision path below.
            uncertain = edits.uncertain_of_ticket(ticket) if in_scope else ()
            # A ticket that the family rank holds is dropped too; its cells and findings wait on the paths below.
            skipped = any(issue in follow.skipped for issue in ledger.ticket_proposals(ticket["id"]))
            ranked = (("skipped by the declaration step",) if skipped else
                      _rank_waits(ledger, ticket, ticket_family, ranked_work.waits(ticket_family), scopes, tip)) if in_scope and not uncertain else ()
            if (in_scope and ticket["kind"] not in ("structure", "proposal")
                    and pending_decision_files.intersection(ticket["files"])):
                ranked = (*ranked, "approved findings await build")
            if in_scope and ticket["kind"] == "proposal" and structure_files.intersection(edits.of_ticket(ticket)):
                continue
            origin = ledger.ticket_origin(ticket["id"]) if in_scope else None
            findings = edits.ticket_findings(origin) if isinstance(origin, style_ledger.ApprovedProposal) else ()
            if findings:
                rename_plan = style_ledger.ticket_file_renames(findings)
                if isinstance(rename_plan, style_ledger.RefusedReservation):
                    skip_refused_ticket(ticket["id"], rename_plan.reason)
                    continue
            if in_scope and isinstance(predecessor, WaitingCheckpoint):
                if uncertain:
                    if build_turn:
                        continue
                    raise style_ledger.LedgerError("selected footprint is uncertain")
                checkpoint = checkpoint_selection(predecessor, ledger, changes, edits.of_ticket(ticket), findings)
                if isinstance(checkpoint, WaitingForMerge):
                    if not build_turn:
                        return checkpoint
                    saved_waits.append(checkpoint)
                    continue
            if (in_scope and not uncertain and not ranked
                    and not any(busy.contains(path) for path in edits.of_ticket(ticket))):
                sync = ticket_sync_wait(ledger, changes, ticket["kind"], ticket["crate"], ticket["rule"],
                                        edits.of_ticket(ticket), findings)
                if isinstance(sync, WaitingForSync):
                    if not build_turn:
                        return sync
                    saved_waits.append(sync)
                    continue
                if not assign_for_refill(ticket["id"]):
                    continue
                for extra in ledger.queued_tickets(unit):
                    if extra["id"] == ticket["id"]:
                        continue
                    if extra["family"] != ticket["family"]:
                        continue
                    if {ticket["kind"], extra["kind"]} == {"structure", "proposal"}:
                        continue
                    if style_config.config_for_unit(unit, ledger.staff_resolver().record).assignment(ledger.unit_name(unit)).open_tickets > 1:
                        continue
                    if wait_for_destination(extra):
                        continue
                    ledger.ticket_drop(extra["id"])
                    print(f"dropped {extra['id']}: files busy")
                if isinstance(origin, style_ledger.ApprovedProposal):
                    for issue in origin.issues:
                        style_proposals.proposal_command("start", str(issue))
                write_phase(ledger, ledger.ticket_get(ticket["id"]), plan, text)
                return PhaseWritten(ticket["id"])
            if in_scope and wait_for_destination(ticket):
                continue
            ledger.ticket_drop(ticket["id"])
            reason = ((f"{uncertain[0]} has a path attribute the rename gate cannot read" if uncertain
                       else ranked[0] if ranked else "files busy")
                      if in_scope else "outside pilot scope")
            print(f"dropped {ticket['id']}: {reason}")
        return NoAvailableWork()

    if build_turn:
        deferred = tuple(ticket for ticket in queued if ticket["kind"] != "proposal")
    else:
        priorities = [work_order(candidate.kind, candidate.family, candidate.crate, blocking_counts)
                      for candidate in coverage if candidate.kind == "structure"
                      or not pending_decision_files.intersection(candidate.files)]
        priorities.extend(work_order("structure" if definition.tier == "D" else "proposal",
                                     cast(rules.Family, definition.family),
                                     style_proposals.crate_for(directories, findings[0].path), blocking_counts)
                          for issue, findings in unbuilt.items() if queued and findings
                          and (definition := catalog_definition(definitions, frontmatter(issue).get("style_rule", [""])[0]))
                          is not None)
        has_structure_candidate = any(candidate.kind == "structure" for candidate in coverage)
        deferred = tuple(ticket for ticket in queued
                         if (ticket["kind"] == "proposal" and has_structure_candidate)
                         or ((ticket["kind"] == "structure" or not pending_decision_files.intersection(ticket["files"]))
                             and any(priority < work_order(ticket["kind"], cast(rules.Family, ticket["family"]),
                                                           ticket["crate"], blocking_counts) for priority in priorities)))
    immediate = take_queued(tuple(ticket for ticket in queued if ticket not in deferred))
    if not isinstance(immediate, NoAvailableWork):
        return immediate
    # Dropping a queued ticket releases its findings for decision selection below.
    if queued:
        unbuilt = {issue.path: decision_members(issue.path) for issue in decisions
                   if catalog_definition(definitions, issue.value("style_rule")) is not None}
        decision_findings = unbuilt
    def take_reads(candidates: tuple[TicketSelection, ...]) -> PhaseWritten | WaitingForMerge | WaitingForSync | NoAvailableWork:
        overlap_wait: WaitingForMerge | NoCheckpointBlock = NoCheckpointBlock()
        for selected in candidates:
            checkpoint = checkpoint_selection(predecessor, ledger, changes, selected.files)
            if isinstance(checkpoint, WaitingForMerge):
                if build_turn:
                    saved_waits.append(checkpoint)
                else:
                    overlap_wait = checkpoint
                continue
            # Code-changing tickets wait for these inputs; a structure read judges the unit's current source.
            changed: list[UnsyncedChange] = ([unsynced[path] for path in selected.files if path in unsynced]
                       if selected.kind != "structure" else [])
            if changed:
                print(f"waiting for sync: {' '.join(filter(None, (selected.kind, selected.crate, selected.rule)))}: "
                      + changed[0].line(tip))
                continue
            sync = ticket_sync_wait(ledger, changes, selected.kind, selected.crate, selected.rule, selected.files)
            if isinstance(sync, WaitingForSync):
                if not build_turn:
                    return sync
                saved_waits.append(sync)
                continue
            retained = next((ticket for ticket in ledger.queued_tickets(unit)
                             if ticket["kind"] == selected.kind and ticket["family"] == selected.family
                             and ticket["crate"] == selected.crate and tuple(ticket["files"]) == selected.files
                             and tuple(ticket["rules"]) == selected.rules), None)
            ticket_id = retained["id"] if retained is not None else ledger.next_ticket_id()
            if retained is None:
                ledger.ticket_add(ticket_id, unit, selected.kind, selected.family, selected.crate, list(selected.files),
                                  list(selected.rules), selected.rule,
                                  [dict(rule=site.rule, path=site.path, line=site.line, text=site.text) for site in selected.sites],
                                  cells=selected.cells)
            if not assign_for_refill(ticket_id):
                continue
            write_phase(ledger, ledger.ticket_get(ticket_id), plan, text)
            return PhaseWritten(ticket_id)
        return overlap_wait if isinstance(overlap_wait, WaitingForMerge) else NoAvailableWork()

    def take_structure(structure_busy: BusyFiles) -> PhaseWritten | WaitingForMerge | WaitingForSync | NoAvailableWork:
        return take_reads(tuple(ticket for ticket in ranked_candidates(
            repo, ledger, structure_busy, families, scope, scopes, base, first_files, definitions, cells, context=context)
            if ticket.kind == "structure"))

    if "modules" in families and not build_turn:
        result = take_structure(busy)
        if isinstance(result, PhaseWritten):
            return result

    # One line for each waiting file that holds the unit's own work: a pending cell in scope or an unbuilt finding.
    own = {cell.path for cell in cells if cell.family in families and cell.state in ("open", "stale")
           and crate_in_scope(scope, cell.crate)} | {finding.path for findings in unbuilt.values() for finding in findings}
    for path in sorted(own.intersection(waits)):
        print(waits[path].line())
    for issue in decisions:
        rule = issue.value("style_rule")
        definition = cast(rules.Rule, catalog_definition(definitions, rule))
        if definition.family is None:
            continue
        family = definition.family
        waits = ranked_work.waits(family)
        findings = unbuilt[issue.path]
        if not findings or issue.path in follow.closes:
            continue
        # The step wrote none of a skipped decision's findings, so the gone-file and moved-site waives must not write them either.
        if issue.path in follow.skipped:
            print(f"waiting {issue.path}: skipped by the declaration step")
            continue
        own = tuple(outcomes[finding.finding_id] for finding in findings)
        # The answer changed after this refill read the decision as approved, so it waits for the next refill.
        if any(isinstance(outcome, style_ledger.RenameAwaitingApproval) for outcome in own):
            print(f"waiting {issue.path}: no longer approved")
            continue
        left: dict[str, style_ledger.DeclarationLeft] = {
            outcome.finding.finding_id: outcome for outcome in own if isinstance(outcome, style_ledger.DeclarationLeft)}
        left_waits: Counter[tuple[str, str]] = Counter()
        for outcome in left.values():
            match outcome:
                case style_ledger.DeclaredInSeveralFiles():
                    where = f"declared in {len(outcome.paths)} files: {', '.join(sorted(outcome.paths))}"
                case style_ledger.DeclaredInAnotherCrate():
                    where = f"declared in another crate: {outcome.path}"
                case style_ledger.DeclarationGoneFromFile():
                    where = "declaration gone"
                case style_ledger.TraitIdentityUncertain():
                    where = "trait identity uncertain"
                case style_ledger.StatementNotFollowed():
                    where = f"its function moved to {outcome.path}; {outcome.reason}"
                case style_ledger.OutsideRenameUnresolved():
                    where = style_ledger.outside_evidence_line(outcome.evidence)
                case _:
                    assert_never(outcome)
            if (isinstance(outcome, (style_ledger.DeclaredInSeveralFiles, style_ledger.DeclaredInAnotherCrate,
                                     style_ledger.DeclarationGoneFromFile))
                    and isinstance(outcome.evidence, style_ledger.OutsideRenameNotProven)):
                where += "; " + style_ledger.outside_evidence_line(outcome.evidence)
            left_waits[(outcome.finding.path, where)] += 1
        style_proposals.print_finding_waits(issue.path, left_waits)
        read = {outcome.finding.finding_id for outcome in own if not isinstance(outcome, style_ledger.DeclarationNotRead)}
        withdrew = any(isinstance(outcome, style_ledger.DeclarationRemoved) for outcome in own)
        built = any(isinstance(outcome, style_ledger.DeclarationRenamed) for outcome in own)
        findings = tuple(finding for finding in decision_findings[issue.path]
                         if finding.finding_id not in left)
        # File presence is current even for a previously read declaration; moved-site proof needs only unread findings.
        unread_findings = tuple(finding for finding in findings if finding.finding_id not in read)
        present = style_proposals.files_at(repo, tip, tuple(sorted({finding.path for finding in findings})))
        moved = sites.destinations(tuple(finding for finding in unread_findings if finding.path in present))
        by_file: dict[str, list[style_ledger.HeldFinding]] = defaultdict(list)
        gone: dict[str, list[str]] = defaultdict(list)
        blocked = {finding.path for finding in findings
                   if not crate_in_scope(scope, style_proposals.crate_for(directories, finding.path))
                   or busy.contains(finding.path) or finding.path in structure_files or finding.path in unsynced}
        lower = {finding.finding_id for finding in findings
                 if style_proposals.ranked_below_unit(family, style_proposals.crate_for(directories, finding.path), scopes)
                 and finding.finding_id not in moved and (finding.finding_id in read or finding.path in present)}
        # A cheap wait avoids extra site proof unless a later judgment could waive the finding.
        # Keep that waiver's existing site condition even when its file is blocked.
        superseding = {finding.finding_id: ledger.judged_again_without(finding, definition)
                       for finding in findings if finding.finding_id in lower and finding.path in blocked}
        site_evidence = ledger.finding_sites(
            (finding for finding in findings if finding.finding_id in lower
             and (finding.path not in blocked or isinstance(superseding[finding.finding_id], style_ledger.SupersedingJudgment))), tip)
        site_waits: Counter[tuple[str, str]] = Counter()
        for finding in findings:
            # Use the stored row as evidence for a projected location.
            if finding.path not in present:
                gone[f"{finding.path} is not in synced commit {tip}"].append(finding.finding_id)
            elif finding.finding_id in moved:
                gone[f"{finding.path} site moved to {moved[finding.finding_id]} in synced commit {tip}"].append(finding.finding_id)
            elif (finding.finding_id in site_evidence
                  and not isinstance(site_evidence[finding.finding_id],
                                     (style_ledger.UnchangedSite, style_ledger.FilingEligibleWithoutHistory))):
                # A lower-rank finding judged at an older file builds only once the judgment that reads the file again
                # holds it again; a judgment that does not hold it settles it.
                judged_again = (superseding[finding.finding_id] if finding.finding_id in superseding
                                else ledger.judged_again_without(finding, definition))
                match judged_again:
                    case style_ledger.SupersedingJudgment(judgment_id=judgment):
                        gone[f"{finding.path} judged again in judgment {judgment} without it"].append(finding.finding_id)
                    case style_ledger.NotJudgedAgain():
                        site_waits[(finding.path, "changed since it was judged")] += 1
            else:
                by_file[finding.path].append(finding)
        style_proposals.print_finding_waits(issue.path, site_waits)
        # A finding in a removed file, whose site a merge moved to another file, or whose changed file a later judgment
        # read without it, can never build at its site, so it is waived and the decision can close.
        for words, finding_ids in sorted(gone.items()):
            _ = ledger.decline_findings(finding_ids, words, style_ledger.WaiveByLedger())
            print(f"waived {len(finding_ids)} findings in {issue.path}: {words}")
        if (gone or withdrew or built) and style_proposals.close_finished_decision(ledger, issue.path):
            closed = True
            continue
        outside = {path for path in by_file if not crate_in_scope(scope, style_proposals.crate_for(directories, path))}
        if outside:
            print(f"waiting {issue.path}: outside pilot scope")
        for path in by_file.keys() & waits.keys() - blocked:
            by_file[path] = [finding for finding in by_file[path] if exemptions.allows(finding, family)]
        structure_held = by_file.keys() & structure_files - outside
        for path in sorted(structure_held):
            print(f"waiting {issue.path}: {path} has pending or open structure work")
        held = structure_held | {path for path in by_file if path not in outside and (not by_file[path] or busy.contains(path))}
        for path in sorted(held - structure_held - set(waits)):
            print(f"waiting {issue.path}: {path} busy")
        # A file that a commit on the unit base changed waits for the sync that reads it.
        changed = sorted(path for path in set(by_file) - outside - held if path in unsynced)
        for path in changed:
            print(f"waiting {issue.path}: {unsynced[path].line(tip)}")
        # A finding whose change edits another busy file waits, and so does a file rename whose edit the gate cannot
        # prove; the other findings of its file stay available.
        footprint_waits: Counter[tuple[str, str]] = Counter()
        edits.prepare(finding for path in set(by_file) - outside - held - set(changed) for finding in by_file[path])
        for path in sorted(set(by_file) - outside - held - set(changed)):
            free: list[style_ledger.HeldFinding] = []
            for finding in by_file[path]:
                uncertain = edits.uncertain(finding)
                if uncertain:
                    footprint_waits[(finding.path, f"{uncertain[0]} has a path attribute the rename gate cannot read")] += 1
                    continue
                structure_path = next((path for path in edits.of(finding) if path in structure_files), None)
                if structure_path is not None:
                    footprint_waits[(finding.path, f"edits {structure_path}, waiting for structure")] += 1
                    continue
                edited = next((edited for edited in edits.of(finding) if busy.contains(edited)), None)
                if edited is not None:
                    footprint_waits[(finding.path, f"edits {edited}, busy")] += 1
                    continue
                rename_plan = style_ledger.ticket_file_renames((finding,))
                if isinstance(rename_plan, style_ledger.RefusedReservation):
                    footprint_waits[(finding.path, rename_plan.reason)] += 1
                    continue
                free.append(finding)
            by_file[path] = free
        style_proposals.print_finding_waits(issue.path, footprint_waits)
        main_edits = edits_at_main(ledger, changes)
        if main_edits is not None:
            main_edits.prepare(finding for path in set(by_file) - outside - held - set(changed) for finding in by_file[path])
        for path in sorted(set(by_file) - outside - held - set(changed)):
            members = tuple(by_file[path])
            if not members:
                continue
            footprint = tuple(dict.fromkeys(edited for finding in members for edited in edits.of(finding)))
            checkpoint = checkpoint_selection(predecessor, ledger, changes, footprint, members, main_edits)
            sync = ticket_sync_wait(ledger, changes, "proposal", style_proposals.crate_for(directories, path), rule,
                                    footprint, members, main_edits)
            if isinstance(checkpoint, WaitingForMerge) or isinstance(sync, WaitingForSync):
                by_file[path] = []
                if isinstance(decision_wait, NoAvailableWork):
                    if isinstance(checkpoint, WaitingForMerge):
                        decision_wait = checkpoint
                    elif isinstance(sync, WaitingForSync):
                        decision_wait = sync
        available = tuple(sorted(path for path in set(by_file) - outside - held - set(changed) if by_file[path]))
        if not available:
            continue
        for crate in dict.fromkeys(style_proposals.crate_for(directories, path) for path in available):
            members = tuple(finding for path in available if style_proposals.crate_for(directories, path) == crate
                            for finding in by_file[path])
            candidates_from_decisions.append(BuildableDecision(issue.path, definition, crate, members))
    ordered_decisions = tuple(sorted(candidates_from_decisions, key=lambda candidate: work_order(
        "structure" if candidate.definition.tier == "D" else "proposal",
        cast(rules.Family, candidate.definition.family), candidate.crate, blocking_counts)))
    while ordered_decisions:
        primary = ordered_decisions[0]
        family = next(owned for owned in families if owned == primary.definition.family)
        if not build_turn:
            earlier = take_queued(tuple(ticket for ticket in deferred
                                 if work_order(ticket["kind"], cast(rules.Family, ticket["family"]),
                                               ticket["crate"], blocking_counts)
                                 < work_order("structure" if primary.definition.tier == "D" else "proposal",
                                              family, primary.crate, blocking_counts)))
            if not isinstance(earlier, NoAvailableWork):
                return earlier
        higher_families: tuple[rules.Family, ...] = (tuple(
            owned for owned in families if family_rank(owned) < family_rank(family))
            if primary.definition.tier != "D" and not build_turn else ())
        higher = (tuple(ticket for ticket in ranked_candidates(
            repo, ledger, busy, higher_families, scope, scopes, base, first_files, definitions, cells, context=context)
            if ticket.kind != "structure") if higher_families else ())
        if higher:
            result = take_reads(higher)
            if isinstance(result, PhaseWritten):
                return result
        batch = fill_decision_batch(repo, tip, tuple(candidate for candidate in ordered_decisions
                                                    if candidate.definition.family == family), family, ledger=ledger)
        ticket_id = ledger.next_ticket_id()
        ledger.ticket_add(ticket_id, unit, "proposal", family, batch.crate,
                          list(batch.files), sorted({finding.rule for finding in batch.findings}),
                          proposal=str(batch.primary), proposals=batch.decisions,
                          finding_ids=tuple(finding.finding_id for finding in batch.findings))
        if not assign_for_refill(ticket_id):
            refused = {finding.finding_id for finding in batch.findings}
            ordered_decisions = tuple(replace(candidate, findings=remaining) for candidate in ordered_decisions
                                      if (remaining := tuple(finding for finding in candidate.findings
                                                             if finding.finding_id not in refused)))
            continue
        for decision in batch.decisions:
            style_proposals.proposal_command("start", str(decision))
        write_phase(ledger, ledger.ticket_get(ticket_id), plan, text)
        if closed:
            style_proposals.renumber()
        return PhaseWritten(ticket_id)
    # As complete does, one renumber follows every decision this refill closed.
    if closed:
        style_proposals.renumber()
    if build_turn and not isinstance(decision_wait, NoAvailableWork):
        saved_waits.append(decision_wait)
    coverage_busy = busy
    if build_turn and "modules" in families:
        queued_structure = take_queued(tuple(ticket for ticket in deferred if ticket["kind"] == "structure"))
        if isinstance(queued_structure, PhaseWritten):
            return queued_structure
        deferred = tuple(ticket for ticket in deferred if ticket["kind"] != "structure")
        queued_structure_paths = frozenset(path for ticket in ledger.queued_tickets(unit)
                                           if ticket["kind"] == "structure"
                                           for path in ledger.pipeline_footprint(ticket, frozenset()))
        coverage_busy = replace(busy, paths=busy.paths | queued_structure_paths)
        result = take_structure(coverage_busy)
        if isinstance(result, PhaseWritten):
            return result
    if deferred:
        queued_result = take_queued(deferred)
        if not isinstance(queued_result, NoAvailableWork):
            return queued_result
    if not build_turn and not isinstance(decision_wait, NoAvailableWork):
        return decision_wait
    candidates = ranked_candidates(repo, ledger, coverage_busy, families, scope, scopes, base, first_files, definitions, cells, context=context)
    if candidates:
        result = take_reads(candidates)
        if isinstance(result, PhaseWritten) or not saved_waits:
            return result
    if saved_waits:
        return saved_waits[0]
    blocked_crates: set[str] = set()
    for family in families:
        refill = _refill_cells(ledger, cells, base, family, scope, ranked_work.waits(family), definitions, context)
        if isinstance(base, UnitBranchTip) and refill.judged_at_base:
            merge = ledger.style_merge_changes(refill.judged_at_base, base.commit)
            if isinstance(merge, style_ledger.StyleMergeChanges):
                return MergeStyleBranchFirst(len(merge.cells), base.commit, merge.style_branch)
        pending = tuple(cell for cell in refill.cells if cell.state in ("open", "stale")
                        and crate_in_scope(scope, cell.crate))
        structure = tuple(cell for cell in pending if cell.tier == "D")
        own = tuple(cell for cell in pending if cell.family == family)
        blocked_crates.update(crate for crate in {cell.crate for cell in own}
                              if all(blocked_by_structure(cell, structure) for cell in own if cell.crate == crate))
    if blocked_crates:
        return WaitingForStructure(tuple(sorted(blocked_crates)), len(ledger.unclassified_rules()))
    return NoAvailableWork()


def family_idle_reason(family: rules.Family, result: PhaseWritten | NoAvailableWork | WaitingForStructure |
                       MergeStyleBranchFirst | UnitNeedsSyncedTip | WaitingForSync | WaitingForMerge) -> FamilyIdleReason:
    if isinstance(result, WaitingForSync):
        reason = "waiting for sync" + (f" ({result.reason})" if result.reason else "")
    elif isinstance(result, WaitingForMerge):
        reason = "waiting for merge" + (f" ({result.reason})" if result.reason else "")
    elif isinstance(result, WaitingForStructure):
        reason = "waiting for structure: " + ", ".join(result.crates)
    elif isinstance(result, MergeStyleBranchFirst | UnitNeedsSyncedTip):
        reason = "merge the style branch first"
    else:
        reason = "no available work"
    return FamilyIdleReason(family, reason)


def select_family_work(ledger: style_ledger.Ledger, unit: str, branch: str, plan: Path, repo: Path,
                       doc: Path, text: str, scope: PilotScope, busy: BusyFiles, first_files: frozenset[str],
                       definitions: Mapping[str, rules.Rule], changes: MainChanges | UnknownMainChanges,
                       predecessor: WaitingCheckpoint | NoCheckpointBlock) -> (PhaseWritten | NoAvailableWork |
                       WaitingForStructure | MergeStyleBranchFirst | UnitNeedsSyncedTip | WaitingForSync | WaitingForMerge):
    config = style_config.config_for_unit(unit, ledger.staff_resolver().record)
    families = config.assignment(ledger.unit_name(unit)).families
    family = min(families, key=family_rank)
    result = _select_phase(ledger, unit, branch, plan, repo, doc, text, scope, busy, first_files,
                           definitions, changes, predecessor, family=family, families=families)
    if isinstance(result, PhaseWritten):
        return result
    return replace(result, families=tuple(family_idle_reason(family, result) for family in families))


@dataclass(frozen=True)
class NoWorkerDispatch:
    """The caller manages the unit's worker dispatch."""


_NO_WORKER_DISPATCH = NoWorkerDispatch()


def restore_ticket_worker(run: Path, worktree: Path, plan: Path, ticket_id: str,
                          authorized: tuple[str, ...]) -> None:
    """Restore one ticket's phase and submit only a missing or failed worker dispatch."""
    from scripts.direct import phase_reservation
    from scripts.lib import build_folders, unit_runs
    from scripts.whoami import quota_state

    match = next(match for match in PHASE.finditer(plan.read_text()) if match.group("id") == ticket_id)
    phase = re.search(r"^### Phase (\d+)", match.group(0))
    assert phase is not None
    phase_id = phase.group(1)
    slot = "style-ticket-" + ticket_id
    directory = phase_reservation.phase_directory(run, phase_id)
    directory = build_folders.create_build_folder(build_folders.StableOwnerFolder(
        directory.name, build_folders.ExplicitBuildParent(directory.parent)))
    prompt = directory / "ticket-work-order.md"
    paths = directory / "ticket-paths.txt"
    if not prompt.exists():
        header = (
            "We believe in three gods, Simple, Fast and Beautiful, with correctness as the floor beneath them.\n"
            "Type Design Contract: ~/.claude/docs/type_design.md applies to the code you change.\n"
            "Edit only the listed paths.\n"
            f"Read the current authorized paths in {paths}. A successful widen updates this list.\n"
            "Run no git add, commit, stash, reset or checkout.\n"
            "After you start a detached run, end your turn. Its result arrives as your next message.\n"
            "Write your summary after the last result arrives.\n\n"
        )
        atomic_write(prompt, (header + match.group(0)).encode())
    record_path = run / unit_runs.STATE_FILE
    record = cast(dict[str, object], json.loads(record_path.read_text())) if record_path.exists() else {}
    passes = cast(dict[str, dict[str, object]], record.get("pass", {}))
    passed = passes.get(slot, {})
    if passed.get("status") != "active" or not paths.exists():
        atomic_write(paths, ("\n".join(authorized) + "\n").encode())
    commands: list[list[str]] = []
    if not record:
        commands.append([str(SCRIPTS / "lib/py"), str(SCRIPTS / "direct/progress_history.py"), "start-run",
                         "--session-dir", str(run), "--working-dir", str(worktree)])
    commands.append([str(SCRIPTS / "lib/py"), str(SCRIPTS / "direct/progress_history.py"), "start-phase",
                     "--session-dir", str(run), "--phase-id", phase_id, "--phase-title", ticket_id])
    if passed.get("status") not in ("active", "completed"):
        if quota_state.no_worker_mode():
            print(f"{slot}: {quota_state.NO_WORKER_START}")
        else:
            commands.append(["bash", str(SCRIPTS / "direct/assign.sh"), "--role", "implement", "--new-worker", slot,
                             "--session-dir", str(run), "--phase", phase_id, "--prompt", str(prompt),
                             "--cwd", str(worktree), "--paths", str(paths)])
    for command in commands:
        result = subprocess.run(command, cwd=worktree, capture_output=True, text=True, check=False)
        if result.returncode:
            raise style_ledger.LedgerError(failure_detail(result) or "worker dispatch failed")


def _discard_finished_phases(ledger: style_ledger.Ledger, plan: Path, original: str) -> str:
    text, changes = discard_finished(ledger, original)
    if text != original:
        atomic_write(plan, text.encode())
    for change in changes:
        print(change)
    return text


def _next_phase(unit: str, plan: Path, repo: Path, run: Path | NoWorkerDispatch) -> NextPhase:
    plan, repo = plan.expanduser().resolve(), repo.expanduser().resolve()
    resolver = session_staff.RowResolver(staff.snapshot())
    config = style_config.config_for_unit(unit, resolver.record)
    doc = config.route.doc
    row = next((row for row in unit_worktrees(doc, resolver=resolver) if row.unit == unit), None)
    if row is None:
        raise style_ledger.LedgerError(f"{unit}: no staff row under {doc}")
    expected = unit_plan_path(unit, row.worktree).resolve()
    if plan != expected:
        raise style_ledger.LedgerError(f"--plan must be the unit worktree's own copy: {expected}")
    original = plan.read_text()
    settings = unit_plan_settings(original, repo)
    scope = settings.pilot_scope
    with style_ledger.open_ledger(repo, resolver=resolver) as ledger:
        unit = str(row.staff_id)
        definitions = {rule.rule_id: rule for rule in rules.load_rules(repo)}
        times = style_next_adapter.next_stage_times.get()
        if times is None:
            _ = ledger.withdraw_superseded(definitions)
            style_proposals.complete(ledger)
            text = _discard_finished_phases(ledger, plan, original)
        else:
            _ = times.call("withdrawal", ledger.withdraw_superseded, definitions)
            times.call("proposals", style_proposals.complete, ledger)
            text = times.call("publication", _discard_finished_phases, ledger, plan, original)
        opened = ledger.ticket_open(unit)
        predecessor: WaitingCheckpoint | NoCheckpointBlock = NoCheckpointBlock()
        assigned = tuple(ticket for ticket in opened if ticket["state"] == "assigned")
        limit = config.assignment(row.unit).open_tickets
        for ticket in assigned:
            try:
                ledger.check_ticket_pipeline(ticket["id"])
            except (OSError, ValueError, subprocess.CalledProcessError) as error:
                return WaitingForMerge(ticket["id"], ticket["checkpoint"], f"footprint unknown: {error}")
            origin = ledger.ticket_origin(ticket["id"])
            if isinstance(origin, style_ledger.ApprovedProposal):
                for issue in origin.issues:
                    if times is None:
                        style_proposals.proposal_command("start", str(issue))
                    else:
                        times.call("publication", style_proposals.proposal_command, "start", str(issue))
            if times is None:
                write_phase(ledger, ticket, plan, text)
            else:
                times.call("publication", write_phase, ledger, ticket, plan, text)
            text = plan.read_text()
        if isinstance(run, Path):
            for ticket in assigned:
                paths = ticket_paths(ledger, ticket, row.worktree)
                if times is None:
                    restore_ticket_worker(run, row.worktree, plan, ticket["id"], paths)
                else:
                    times.call("publication", restore_ticket_worker, run, row.worktree, plan, ticket["id"], paths)
        if style_config.refill_selection() == style_config.ReaderSource.RUST:
            return _rust_next_phase(RustRefill(ledger, row, config, doc, plan, repo, text, settings.first_files, limit),
                                    resolver.record, at_capacity=len(assigned) >= limit)
        waiting = tuple(ticket for ticket in opened if ticket["state"] == "checkpointed")
        if len(waiting) >= 2:
            ticket = waiting[0]
            return WaitingForMerge(ticket["id"], ticket["checkpoint"], "two waiting checkpoints")
        if opened:
            try:
                peers = tuple(waiting_checkpoint(ledger, ticket, row.branch, concurrent=bool(assigned) or len(opened) > 1)
                              for ticket in opened)
                first = next(iter(peers))
                predecessor = (first if len(peers) == 1 else OpenTicketFootprints(
                    first.ticket_id, first.commit, first.files, first.crates, peers))
            except (OSError, ValueError, subprocess.CalledProcessError) as error:
                ticket = next(iter(opened))
                return WaitingForMerge(ticket["id"], ticket["checkpoint"], f"footprint unknown: {error}")
        try:
            tip = synced_tip(ledger)
        except style_ledger.LedgerError as error:
            if isinstance(predecessor, WaitingCheckpoint):
                return WaitingForMerge(predecessor.ticket_id, predecessor.commit, f"footprint unknown: {error}")
            ledger.wait_for_sync(unit)
            return WaitingForSync(0, f"touched set unknown: {error}")
        changes_on_main = main_changes(ledger, config.route.branch_point, tip)
        if isinstance(changes_on_main, UnknownMainChanges):
            if isinstance(predecessor, WaitingCheckpoint):
                return WaitingForMerge(predecessor.ticket_id, predecessor.commit, f"footprint unknown: {changes_on_main.reason}")
            ledger.wait_for_sync(unit)
            return WaitingForSync(0, f"touched set unknown: {changes_on_main.reason}")
        concurrent = limit > 1 or len(assigned) > 1
        pending_sync = publication_path(row.worktree, "pending-sync")
        if concurrent and pending_sync.exists():
            target = pending_sync.read_text().strip()
            merged = subprocess.run(["git", "-C", str(row.worktree), "merge-base", "--is-ancestor", target, "HEAD"],
                                    capture_output=True, check=False)
            if merged.returncode == 0:
                pending_sync.unlink()
        if (concurrent and assigned and changes_on_main.paths
                and subprocess.run(["git", "-C", str(row.worktree), "merge-base", "--is-ancestor",
                                    changes_on_main.pushed_tip, "HEAD"], capture_output=True, check=False).returncode != 0):
            atomic_write(pending_sync, (changes_on_main.pushed_tip + "\n").encode())
            if assigned and len(assigned) >= limit:
                ledger.clear_sync_wait(unit)
                return Resumed(assigned[0]["id"])
            ledger.wait_for_sync(unit)
            return WaitingForSync(0, "main moved while tickets are assigned")
        if concurrent and pending_sync.exists():
            if assigned and len(assigned) >= limit:
                ledger.clear_sync_wait(unit)
                return Resumed(assigned[0]["id"])
            ledger.wait_for_sync(unit)
            return WaitingForSync(0, "queued main sync")
        if assigned and len(assigned) >= limit:
            ledger.clear_sync_wait(unit)
            return Resumed(assigned[0]["id"])
        # The catalog read above serves reconciliation and both refill passes.
        def select(busy: BusyFiles) -> PhaseWritten | NoAvailableWork | WaitingForStructure | MergeStyleBranchFirst | UnitNeedsSyncedTip | WaitingForSync | WaitingForMerge:
            try:
                result = select_family_work(ledger, unit, row.branch, plan, repo, doc, text, scope, busy, settings.first_files,
                                            definitions, changes_on_main, predecessor)
                # Keep catalog diagnostics with the result while its ledger is already open.
                return replace(result, unclassified=len(ledger.unclassified_rules())) if isinstance(result, PhaseWritten) else result
            except (OSError, ValueError, style_ledger.LedgerError, subprocess.CalledProcessError) as error:
                if isinstance(predecessor, WaitingCheckpoint):
                    return WaitingForMerge(predecessor.ticket_id, predecessor.commit, f"footprint unknown: {error}")
                raise

        with style_ledger.refill_lock(repo):
            board = berth_board.read_board(repo)
            if isinstance(board, berth_board.BoardUnavailable):
                return board
            busy = busy_files(repo, doc, ledger, unit, board)
            selected = select(busy)
            if isinstance(selected, WaitingForMerge):
                return selected
            if isinstance(predecessor, WaitingCheckpoint) and not isinstance(selected, PhaseWritten):
                return WaitingForMerge(predecessor.ticket_id, predecessor.commit, "no disjoint ticket available",
                                       selected.families)
            # A unit told to merge the style branch acts at once, so it records no sync wait.
            if isinstance(selected, PhaseWritten | MergeStyleBranchFirst | UnitNeedsSyncedTip):
                ledger.clear_sync_wait(unit)
                return selected
            if isinstance(selected, WaitingForSync):
                ledger.wait_for_sync(unit)
                return selected
        ledger.wait_for_sync(unit)
        with style_ledger.refill_lock(repo):
            board = berth_board.read_board(repo)
            if isinstance(board, berth_board.BoardUnavailable):
                return board
            busy = busy_files(repo, doc, ledger, unit, board)
            selected = select(busy)
            if isinstance(selected, WaitingForMerge):
                return selected
            if isinstance(predecessor, WaitingCheckpoint) and not isinstance(selected, PhaseWritten):
                return WaitingForMerge(predecessor.ticket_id, predecessor.commit, "no disjoint ticket available",
                                       selected.families)
            if isinstance(selected, PhaseWritten | MergeStyleBranchFirst | UnitNeedsSyncedTip):
                ledger.clear_sync_wait(unit)
                return selected
            if isinstance(selected, WaitingForStructure | WaitingForSync):
                return selected
            return WaitingForSync(len(ledger.unclassified_rules()), families=selected.families)


@dataclass(frozen=True)
class RustRefill:
    """The inputs of one refill that takes its selection from `cargo style next`."""

    ledger: style_ledger.Ledger
    row: UnitWorktree
    config: style_config.StyleRepositoryConfig
    doc: Path
    plan: Path
    repo: Path
    text: str
    first_files: frozenset[str]
    limit: int


def _refill_decisions(folder: Path, unit: str, *, reads: list[style_next_adapter.DecisionInput] | None = None,
                      direct: Iterable[Path] = ()) -> tuple[Issue, ...]:
    """Find the decisions for refill or collect the files that refill reads."""
    members = staff.snapshot()
    parent = members.parent_of(staff_reference(unit, "unit"))
    owner = parent.id if parent is not None else staff.StaffId("")
    kind = record_store.RecordKind.PROPOSAL
    roots = record_store.known_folders(kind, owner, (folder,), document=record_store.local_document(parent))
    stores = DecisionStores(owner, members, strict=False)
    store_rows: dict[Path, staff.StaffRow | None] = {}
    paths: dict[Path, tuple[Path, staff.StaffRow | None, bool]] = {}

    def scan(root: Path, row: staff.StaffRow | None, *, local: bool) -> None:
        _ = store_rows.setdefault(root, row)
        for path in record_store.stored_paths((root,)):
            _ = paths.setdefault(path, (root, row, local))

    for root in sorted(roots):
        scan(root, parent, local=True)
    if parent is not None and members.find(kind="unit", parent=owner):
        for identity, former in sorted(stores.production_folders.items()):
            if identity != owner:
                for root in sorted(set(former).difference(roots)):
                    scan(root, members.by_id(identity), local=False)

    if reads is not None:
        def record(path: Path, root: Path | None, row: staff.StaffRow | None,
                   source: style_next_adapter.DecisionSource) -> None:
            document = row.doc if row is not None else None
            production = document.path if isinstance(document, (staff.LiveDoc, staff.WrappedDoc)) else None
            reads.append(style_next_adapter.DecisionInput(path, root, production, source))

        for path, (root, row, _) in paths.items():
            record(path, root, row, "scan")
        for path in set(direct).difference(paths):
            if not path.is_file():
                continue
            absolute = Path(os.path.abspath(path))
            root = next((root for root in store_rows if absolute.parent == root or any(
                absolute.is_relative_to(archive) for archive in record_store.archive_folders((root,)))), None)
            record(path, root, store_rows[root] if root is not None else None, "direct")
        return ()

    owned = style_proposals.owned_decision_rules(unit)
    approved: list[Issue] = []
    for path, (_, _, local) in sorted(paths.items(), key=lambda entry: (not entry[1][2], entry[0])):
        issue = Issue(path, record_store.read_header(path))
        if (issue.value("status") == "open" and style_proposals.is_decision(issue)
                and (parent is None or stores.owns(issue, local=local)) and isinstance(decision_answer(issue), ApprovedDecision)
                and issue.value("style_rule").removesuffix("#uncovered") in owned):
            approved.append(issue)
    return tuple(sorted(approved, key=lambda issue: (issue.value("date_created"), issue.path.name)))


def _rust_next_phase(refill: RustRefill, record: staff.StaffSnapshot, *, at_capacity: bool) -> NextPhase:
    """Select with `cargo style next`, then write its effects and the selected phase with the Python writers."""
    ledger, row = refill.ledger, refill.row
    unit = str(row.staff_id)
    times = style_next_adapter.next_stage_times.get()

    def state_with_board() -> style_next_adapter.SelectionState:
        with ThreadPoolExecutor(max_workers=1) as workers:
            board_read = workers.submit(berth_board.read_board, refill.repo)
            return _selection_state(ledger, row, refill.config, refill.doc, refill.repo, refill.first_files,
                                    refill.limit, board_read.result, record)

    with style_ledger.refill_lock(refill.repo):
        if at_capacity:
            state = _selection_state(ledger, row, refill.config, refill.doc, refill.repo, refill.first_files,
                                     refill.limit, style_next_adapter.BoardNotRead(), record)
        else:
            state = state_with_board()
        refused_new_work: dict[str, str] = {}
        while True:
            reply = style_next_adapter.run_cargo_style("next", refill.repo, ledger.database, unit, state)
            # A ticket can leave assignment before Rust reads it. Read the board if selection needs it.
            if isinstance(state.board, style_next_adapter.BoardNotRead) and state.board.required_by(reply):
                state = state_with_board()
                continue
            observed = style_next_adapter.observation(reply["observed"])
            added = {style_reader.json_text(ticket["id"]): json.dumps(
                         {key: value for key, value in ticket.items() if key != "id"}, sort_keys=True)
                     for effect in style_next_adapter.reply_list(reply, "effects") if effect["kind"] == "ticket_add"
                     for ticket in (style_reader.json_object(effect["row"]),)}
            # A new ticket can request the same work under a different ID after a drop.
            repeated_refusal = next((refused_new_work[work] for work in added.values() if work in refused_new_work), None)
            try:
                if times is None:
                    return _publish_rust_reply(refill, reply, observed, repeated_refusal=repeated_refusal)
                return times.call("publication", _publish_rust_reply, refill, reply, observed, repeated_refusal=repeated_refusal)
            except style_next_adapter.RefillNeedsReselection as refusal:
                if refusal.ticket in added:
                    refused_new_work[added[refusal.ticket]] = str(refusal)
                state = state_with_board()


def _publish_rust_reply(refill: RustRefill, reply: dict[str, object], observed: style_next_adapter.Observation, *,
                        repeated_refusal: str | None = None) -> NextPhase:
    ledger, row = refill.ledger, refill.row
    context = style_next_adapter.EffectContext(ledger, row.worktree)
    branch_point = refill.config.route.branch_point
    phase_files: dict[Path, bytes] = {}
    digests = (style_next_adapter.DecisionDigests(ledger.database)
               if isinstance(observed.ledger_revision, style_next_adapter.PresentLedgerRevision) else None)
    with ledger.selection_write():
        live = style_next_adapter.live_observation(refill.repo, ledger, branch_point, row.branch)
        reported = reply.get("decisions_read")
        if reported is None:
            raise style_next_adapter.StaleSelection("stale selection: cargo style next omitted its decision reads")
        reads: list[style_next_adapter.DecisionInput] = []
        unit = str(row.staff_id)
        effects = style_next_adapter.reply_list(reply, "effects")
        status = reply.get("status")
        changes = style_reader.json_object(reply.get("changed", {})).get("status")
        # At capacity, Rust can resume the first assigned ticket before it reads decisions.
        assigned = ledger.assigned_ticket_ids(unit) if status == "resume" else ()
        # A second board read has the wait effect from the first selection pass.
        no_decisions_to_read = (
            (status == "merge_wait" and not effects and changes in ("unread", "unknown"))
            or (status == "unavailable" and all(effect["kind"] != "wait_for_sync" for effect in effects))
            or (status == "sync_wait" and (changes == "unknown"
                or reply.get("reason") in ("main moved while tickets are assigned", "queued main sync")))
            or (bool(assigned) and len(assigned) >= refill.limit and assigned[0] == reply.get("ticket")
                and all(effect["kind"] in ("clear_sync_wait", "write_pending_sync", "delete_pending_sync") for effect in effects))
        )
        if not no_decisions_to_read:
            families = refill.config.assignment(row.unit).families
            direct = (issue for ticket in ledger.queued_tickets(unit)
                      if ticket["family"] in families and ticket["kind"] == "proposal" and ticket["finding_ids"]
                      for issue in ledger.ticket_proposals(ticket["id"]))
            try:
                _ = _refill_decisions(style_config.proposals_folder(refill.doc), ledger.unit_name(unit),
                                      reads=reads, direct=direct)
            except (OSError, Refusal, UnicodeError) as error:
                raise style_next_adapter.StaleSelection(f"stale selection: cannot verify cargo style decision reads: {error}") from error
        if not style_next_adapter.decisions_match(reported, reads, digests=digests):
            raise style_next_adapter.StaleSelection("stale selection: cargo style decision reads differ from the current inputs")
        style_next_adapter.check_current(observed, live)
        if repeated_refusal is not None:
            return WaitingForSync(0, f"cargo style selected the same refused work again ({repeated_refusal})")
        style_next_adapter.apply_effects(context, effects)
        for note in style_next_adapter.reply_list(reply, "notes"):
            print(_note_line(note))
        outcome = _rust_outcome(reply, refill, write=phase_files.__setitem__)
    for path, content in phase_files.items():
        atomic_write(path, content)
    if digests is not None:
        digests.save()
    return outcome


def _selection_state(ledger: style_ledger.Ledger, row: UnitWorktree, config: style_config.StyleRepositoryConfig,
                     doc: Path, repo: Path, first_files: frozenset[str], limit: int,
                     read_board: Callable[[], style_next_adapter.SelectionBoard] | style_next_adapter.BoardNotRead,
                     record: staff.StaffSnapshot) -> style_next_adapter.SelectionState:
    """The production inputs of one unit that `cargo style next` and `cargo style queue` read."""
    unit = str(row.staff_id)
    holder = record.by_id(row.staff_id)
    owner = record.parent_of(holder) if holder is not None else None
    pending = publication_path(row.worktree, "pending-sync")
    families = config.assignment(row.unit).families
    scopes = family_pilot_scopes(doc, repo)
    times = style_next_adapter.next_stage_times.get()
    if isinstance(read_board, style_next_adapter.BoardNotRead):
        # A boardless reply ends before selection reads the files that other units hold.
        holders: dict[str, frozenset[str]] = {}
        board = read_board
    else:
        holders = (unit_file_holders(repo, doc, ledger, unit) if times is None
                   else times.call("dirty_paths", unit_file_holders, repo, doc, ledger, unit))
        board = read_board() if times is None else times.call("board", read_board)
    return style_next_adapter.SelectionState(
        unit=style_next_adapter.UnitIdentity(unit, row.unit, row.branch),
        branch_point=config.route.branch_point,
        families=families,
        first_files=first_files,
        family_pilot_scopes=scopes,
        board=board,
        unit_file_holders=holders,
        open_tickets=limit,
        worktree=row.worktree,
        pending_sync=pending.read_text().strip() if pending.exists() else None,
        proposals_folder=style_config.proposals_folder(doc),
        production_id=str(owner.id) if owner is not None else "",
        mechanical_rules=frozenset(name for entry in mechanical_classes.classes() for name in entry.rules),
    )


def _rust_queue_lines(ledger: style_ledger.Ledger, row: UnitWorktree, doc: Path, repo: Path,
                      board: berth_board.Board, record: staff.StaffSnapshot) -> tuple[str, ...]:
    """The queue lines of one unit from `cargo style queue`, in the form of the Python queue command."""
    config = style_config.config_for_unit(row.unit, record)
    first_files = family_plan_settings(doc, repo, unit=row.unit)[config.assignment(row.unit).families[0]].first_files
    state = _selection_state(ledger, row, config, doc, repo, first_files, config.assignment(row.unit).open_tickets,
                             lambda: board, record)
    reply = style_next_adapter.run_cargo_style("queue", repo, ledger.database, str(row.staff_id), state)
    text = style_reader.json_text
    lines: list[str] = []
    for ticket in style_next_adapter.reply_list(reply, "tickets"):
        files = [text(path) for path in style_reader.json_list(ticket["files"])]
        rules_text = text(ticket["rule"]) or ",".join(text(rule) for rule in style_reader.json_list(ticket["rules"]))
        lines.append(f"{row.unit}: {text(ticket['kind'])} {text(ticket['crate'])} {rules_text} — "
                     + f"{len(files)} files: {', '.join(files)}")
    return tuple(lines)


def _follow_outside_refusal(value: object) -> style_ledger.OutsideRenameNotProven | style_ledger.NoOutsideEvidence:
    refusal = style_reader.json_object(value)
    if refusal["status"] == "none":
        return style_ledger.NoOutsideEvidence()
    proof = style_reader.json_object(refusal["proof"])
    mapped = style_reader.json_object(proof["mapped"])
    text, number = style_reader.json_text, style_reader.json_integer
    site: declarations.MappedSite
    match mapped["kind"]:
        case "mapped_declaration":
            site = declarations.MappedDeclaration(text(mapped["path"]), number(mapped["line"]),
                                                  style_next_adapter.reply_declaration(mapped["declaration"]))
        case "mapped_no_declaration":
            site = declarations.MappedNoDeclaration(text(mapped["path"]), number(mapped["line"]))
        case "unmapped_site":
            site = declarations.UnmappedSite(declarations.MappingFailure(text(mapped["reason"])))
        case kind:
            raise style_ledger.LedgerError(f"cargo style next replied with unknown mapped evidence {kind!r}")
    candidates = style_reader.json_object(proof["candidates"])
    examined: style_ledger.OutsideCandidateCounts | style_ledger.OutsideCandidates | style_ledger.NoOutsideCandidates
    if candidates["kind"] != "examined_candidates":
        examined = style_ledger.NoOutsideCandidates()
    elif "total" in candidates:
        passed = number(candidates["passed"])
        if passed != number(candidates["no_checks"]):
            raise style_ledger.LedgerError("cargo style next replied with different passed and no_checks counts")
        counts = {style_ledger.OutsideFailure(check): number(count)
                  for check, count in style_reader.json_object(candidates["check_counts"]).items()}
        examined = style_ledger.OutsideCandidateCounts(number(candidates["total"]), passed, counts)
    else:
        examined = style_ledger.OutsideCandidates(tuple(
            style_ledger.OutsideCandidate(text(item["path"]), style_next_adapter.reply_declaration(item["declaration"]),
                                          number(item["line"]), number(item["unchanged"]),
                                          number(item["old_nonblank_count"]),
                                          tuple(style_ledger.OutsideFailure(text(check))
                                                for check in style_reader.json_list(item["checks"])))
            for item in map(style_reader.json_object, style_reader.json_list(candidates["items"]))))
    reasons = tuple(style_ledger.OutsideFailure(text(reason)) for reason in style_reader.json_list(proof["reasons"]))
    return style_ledger.OutsideRenameNotProven(site, examined, reasons)


def _follow_note_line(note: Mapping[str, object]) -> str:
    text, number = style_reader.json_text, style_reader.json_integer
    answer = style_reader.json_object(note["outcome"])
    finding_id = text(note["finding_id"])
    path, line = text(note["path"]), number(note["line"])
    if "rule" not in note:
        return f"follow {finding_id} {path}:{line}: {json.dumps(answer, sort_keys=True)}"
    message = style_proposals.FollowMessage
    render = style_proposals.FollowLine(finding_id, text(note["rule"]), path, line).render
    outcome = style_reader.json_object(answer["declaration"])
    status = outcome["status"]
    if status == "finding_site":
        evidence = style_reader.json_object(answer["site_evidence"])
        match evidence["status"]:
            case "unchanged":
                target = style_reader.json_object(evidence["site"])
                return render(message.UNCHANGED, path=text(target["path"]), line=number(target["line"]))
            case "needs_judgment":
                return render(message.NEEDS_JUDGMENT, reason=text(evidence["reason"]))
            case "filing_eligible_without_history":
                return render(message.FILING_ELIGIBLE_WITHOUT_HISTORY)
            case _:
                pass
    if status == "kept_for_open_build":
        return render(message.KEPT_FOR_OPEN_BUILD, ticket=text(outcome["ticket"]))
    if "declaration" not in outcome:
        return f"follow {finding_id} {path}:{line}: {json.dumps(answer, sort_keys=True)}"
    subject = outcome["declaration"]
    if status == "declaration_removed" and isinstance(subject, str):
        return render(message.REMOVED, declaration=subject,
                      reason=style_ledger.DeclarationGone(text(note["tip"])))
    declaration = style_next_adapter.reply_declaration(subject)
    evidence = (_follow_outside_refusal(note["outside_refusal"])
                if status == "outside_rename_unresolved" or outcome.get("evidence") == "outside_rename_not_proven"
                else style_ledger.NoOutsideEvidence())
    match status:
        case "outside_rename_unresolved":
            if not isinstance(evidence, style_ledger.OutsideRenameNotProven):
                raise style_ledger.LedgerError("cargo style next omitted the outside rename refusal")
            return render(message.OUTSIDE_RENAME_UNRESOLVED, refusal=evidence)
        case "declared_in_several_files":
            paths = tuple(map(text, style_reader.json_list(outcome["paths"])))
            return render(message.DECLARED_IN_SEVERAL_FILES, declaration=declaration, paths=paths, outside=evidence)
        case "declared_in_another_crate":
            return render(message.DECLARED_IN_ANOTHER_CRATE, declaration=declaration,
                          path=text(outcome["path"]), outside=evidence)
        case "declaration_gone_from_file":
            return render(message.GONE_FROM_FILE, declaration=declaration, outside=evidence)
        case "trait_identity_uncertain":
            return render(message.TRAIT_IDENTITY_UNCERTAIN, declaration=declaration)
        case "statement_not_followed":
            return render(message.STATEMENT_NOT_FOLLOWED, declaration=declaration,
                          path=text(outcome["path"]), reason=text(outcome["reason"]))
        case "declaration_moved":
            return render(message.MOVED, declaration=declaration, path=text(outcome["path"]), line=number(outcome["line"]))
        case "declaration_removed":
            return render(message.REMOVED, declaration=declaration,
                          reason=style_ledger.DeclarationGone(text(note["tip"])), outside=evidence)
        case "declaration_renamed":
            renamed = style_next_adapter.reply_declaration(outcome["renamed"])
            return render(message.RENAMED, declaration=declaration, name=renamed.name,
                          path=text(outcome["path"]), line=number(outcome["line"]))
        case _:
            raise style_ledger.LedgerError(f"cargo style next replied with unknown follow outcome {status!r}")


def _note_line(note: Mapping[str, object]) -> str:
    """The refill line for one reply note, in the Python selection's form where the note carries its fields."""
    value = style_reader.json_text
    match value(note["kind"]):
        case "rank_wait":
            return f"waiting: {value(note['path'])} has open {value(note['higher_family'])} work"
        case "unsynced_change":
            return (f"waiting for sync: {value(note['ticket'])}: {value(note['path'])} changed in "
                    + f"{value(note['commit'])[:7]}, not in the synced tip {value(note['synced_tip'])[:7]}")
        case "assignment_wait":
            return f"waiting {value(note['ticket'])}: {value(note['reason'])}"
        case "follow":
            return _follow_note_line(note)
        case "decision_skip":
            return f"skipped {value(note['issue'])}: {value(note['reason'])}"
        case "decision_close":
            return f"closed {value(note['issue'])}: {value(note['reason'])}"
        case "decision_wait":
            return f"waiting {value(note['issue'])}: {value(note['reason'])}"
        case "finding_wait":
            count = style_reader.json_integer(note["count"])
            return (f"waiting {value(note['issue'])}: {value(note['path'])} {value(note['reason'])} "
                    + f"({count} finding{'s' if count != 1 else ''})")
        case "decision_waive":
            return (f"waived {style_reader.json_integer(note['count'])} findings in {value(note['issue'])}: "
                    + value(note["reason"]))
        case "made_before_decisions":
            return f"waiting {made_before_decisions(value(note['ticket']))}"
        case kind:
            raise style_ledger.LedgerError(f"cargo style next replied with an unknown note {kind!r}")


def _family_reasons(outcome: Mapping[str, object]) -> tuple[FamilyIdleReason, ...]:
    return tuple(FamilyIdleReason(style_next_adapter.reply_family(style_reader.json_text(item["family"])),
                                  style_reader.json_text(item["reason"]))
                 for item in style_next_adapter.reply_list(outcome, "families"))


def _rust_outcome(reply: Mapping[str, object], refill: RustRefill, *,
                  write: Callable[[Path, bytes], None] = atomic_write) -> NextPhase:
    """The Python refill result for one reply outcome; a selected ticket gets its phase written."""
    text, number = style_reader.json_text, style_reader.json_integer
    families = _family_reasons(reply)
    match text(reply["status"]):
        case "selected":
            ticket = style_reader.json_object(reply["ticket"])
            identity = text(ticket["id"])
            write_rust_phase(refill.ledger, refill.ledger.ticket_get(identity), refill.plan, refill.text,
                             style_reader.json_object(ticket["phase"]), write=write)
            return PhaseWritten(identity)
        case "resume":
            return Resumed(text(reply["ticket"]))
        case "merge_wait":
            return WaitingForMerge(text(reply["ticket"]), text(reply["checkpoint"]), text(reply["reason"]), families)
        case "sync_wait":
            return WaitingForSync(number(reply["count"]), text(reply["reason"]), families)
        case "no_work":
            return WaitingForSync(0, families=families)
        case "structure_wait":
            crates = tuple(text(item) for item in style_reader.json_list(reply["crates"]))
            return WaitingForStructure(crates, number(reply["count"]), families)
        case "merge_style_branch_first":
            return MergeStyleBranchFirst(number(reply["cell_count"]), text(reply["unit_tip"]),
                                         text(reply["style_branch"]), families)
        case "unit_needs_synced_tip":
            return UnitNeedsSyncedTip(text(reply["unit_tip"]), text(reply["synced_tip"]), families)
        case "unavailable":
            prerequisite = style_reader.json_object(reply["prerequisite"])
            return berth_board.BoardUnavailable(text(prerequisite["reason"]))
        case status:
            raise style_ledger.LedgerError(f"cargo style next replied with an unknown status {status!r}")


def next_phase(unit: str, plan: Path, repo: Path, run: Path | NoWorkerDispatch = _NO_WORKER_DISPATCH) -> NextPhase:
    original = plan.expanduser().read_text()
    if any("repair" in line.lower() and re.search(r"status:\s*todo", line)
           for line in original.splitlines() if line.startswith("### Phase ")):
        return RepairFirst()
    resolver = session_staff.RowResolver(staff.snapshot())
    config = style_config.config_for_unit(unit, resolver.record)
    limit = config.assignment(unit).open_tickets
    row = next(row for row in unit_worktrees(config.route.doc, resolver=resolver) if row.unit == unit)
    unit_id = str(row.staff_id)
    with style_ledger.open_ledger(repo, resolver=resolver) as ledger:
        resumed = ledger.assigned_ticket_ids(unit_id)
    written: list[str] = []
    unclassified = 0
    result = _next_phase(unit, plan, repo, run)
    while isinstance(result, PhaseWritten):
        written.append(result.ticket_id)
        unclassified = max(unclassified, result.unclassified)
        with style_ledger.open_ledger(repo) as ledger:
            if isinstance(run, Path):
                ticket = ledger.ticket_get(result.ticket_id)
                paths = ticket_paths(ledger, ticket, row.worktree)
                times = style_next_adapter.next_stage_times.get()
                if times is None:
                    restore_ticket_worker(run, row.worktree, plan, ticket["id"], paths)
                else:
                    times.call("publication", restore_ticket_worker, run, row.worktree, plan, ticket["id"], paths)
            assigned = len(ledger.assigned_ticket_ids(unit_id))
        if assigned >= limit:
            break
        result = _next_phase(unit, plan, repo, run)
    if limit == 1 and len(resumed) <= 1:
        return PhaseWritten(written[0], unclassified) if written else result
    if written or resumed and isinstance(result, Resumed):
        if isinstance(result, PhaseWritten | PhasesReady | WaitingForSync | WaitingForStructure):
            unclassified = max(unclassified, result.unclassified)
        return PhasesReady(tuple(written), resumed, unclassified)
    return result


class SplitRankExemptions(style_proposals.RankExemptions):
    def __init__(self, ledger: style_ledger.Ledger, tip: str, cache: style_ledger.GitReadCache) -> None:
        super().__init__(ledger, tip)
        self.cache: style_ledger.GitReadCache = cache

    @override
    def source(self, path: str) -> str:
        if path not in self.sources:
            self.sources[path] = self.cache.text(self.tip, path)
        return self.sources[path]


class SplitEditedFiles(EditedFiles):
    def __init__(self, repo: Path, ledger: style_ledger.Ledger, base: UnitBase, cache: style_ledger.GitReadCache) -> None:
        super().__init__(repo, ledger, base)
        self.cache: style_ledger.GitReadCache = cache

    @override
    def read(self, named: Mapping[str, tuple[str, ...]]) -> None:
        for commit, paths in named.items():
            self.cache.read(commit, paths)
            for path in paths:
                blob = self.cache.blob(commit, path)
                if not blob:
                    raise style_ledger.CheckCouldNotRun(f"{commit}: no blob for {path}")
                self.blobs[commit, path] = blob
                self.texts[blob] = self.cache.contents[blob].decode(errors="replace")


class SplitMovedSites(style_proposals.MovedSites):
    def __init__(self, ledger: style_ledger.Ledger, tip: str, cache: style_ledger.GitReadCache) -> None:
        super().__init__(ledger, tip)
        self.cache: style_ledger.GitReadCache = cache

    @override
    def lines_at(self, commit: str, path: str) -> frozenset[str]:
        key = (commit, path)
        if key not in self.lines:
            self.lines[key] = frozenset(line.strip() for line in self.cache.text(commit, path).splitlines())
        return self.lines[key]


SplitCategory = Literal["ready", "changed", "structure", "other"]


def classify_split(ledger: style_ledger.Ledger, unit: str, doc: Path, base: UnitBase, scope: PilotScope,
                   busy: BusyFiles, definitions: Mapping[str, rules.Rule], cache: style_ledger.GitReadCache,
                   measured_at: str) -> style_ledger.RecordedSplit:
    """Partition approved filed findings without applying any refill transition."""
    config = style_config.config_for_unit(unit, ledger.staff_resolver().record)
    name = next(row.name for row in ledger.staff_resolver().record.find(kind="unit")
                if row.name == unit or row.id == unit)
    families = config.assignment(name).families
    tip = ledger.synced_commit()
    cache.warm(tip)
    scopes = family_pilot_scopes(doc, ledger.repo)
    ranked_work = style_proposals.ranked_work(ledger, ledger.cells(), scopes, reader=cache)
    exemptions = SplitRankExemptions(ledger, tip, cache)
    edits = SplitEditedFiles(ledger.repo, ledger, base, cache)
    sites = SplitMovedSites(ledger, tip, cache)
    unsynced = unsynced_changes(ledger.repo, base, tip)
    directories = cache.tip(tip).crate_dirs
    try:
        folder = style_config.proposals_folder(doc)
    except Refusal:
        selected: tuple[Issue, ...] = ()
    else:
        selected = style_proposals.approved_decisions(folder, name)
    population: list[tuple[style_ledger.HeldFinding, Path]] = []
    decisions: dict[Path, bool] = {}
    for finding in ledger.held_findings(style_ledger.HeldFindingsInState("filed")):
        if not isinstance(finding.state, style_ledger.Filed):
            continue
        path = finding.state.proposal.expanduser().resolve()
        if path not in decisions:
            if not path.is_file():
                decisions[path] = False
            else:
                issue = Issue(path, frontmatter(path))
                decisions[path] = isinstance(decision_answer(issue), ApprovedDecision)
        definition = catalog_definition(definitions, finding.rule)
        if decisions[path] and definition is not None and definition.family in families:
            population.append((finding, path))
    opened = ledger.open_build_finding_ids()
    # Match the stored proposal key exactly as refill does. A merged build still holds its findings.
    unbuilt = {finding.finding_id: issue for issue in selected if catalog_definition(definitions, issue.value("style_rule")) is not None
               for finding in _unbuilt_findings(ledger, issue.path)}
    pending = tuple(finding for finding, _path in population
                    if finding.finding_id not in opened and finding.finding_id in unbuilt)
    reading = (ledger.declaration_reading((finding.finding_id for finding in pending), style_proposals.approved_decision)
               if pending else style_ledger.DeclarationReading(tip, ()))
    outcomes = {outcome.finding.finding_id: outcome for outcome in reading.outcomes}
    skipped: set[Path] = set()
    for outcome in reading.outcomes:
        if isinstance(outcome, style_ledger.DeclarationMoved | style_ledger.DeclarationRemoved):
            if not isinstance(outcome.finding.state, style_ledger.Filed):
                continue
            path = outcome.finding.state.proposal
            try:
                require_generated_body(path)
                _ = style_proposals.decision_parent(path)
            except (style_ledger.LedgerError, Refusal):
                skipped.add(path.resolve())
    counts: Counter[SplitCategory] = Counter()
    for finding, path in population:
        if finding.finding_id in opened:
            counts["ready"] += 1
            continue
        issue = unbuilt.get(finding.finding_id)
        if issue is None or path in skipped or (definition := catalog_definition(definitions, issue.value("style_rule"))) is None:
            counts["other"] += 1
            continue
        definition = cast(rules.Rule, catalog_definition(definitions, finding.rule))
        family = definition.family
        assert family is not None
        waits = ranked_work.waits(family)
        outcome = outcomes[finding.finding_id]
        if isinstance(outcome, style_ledger.DeclarationMoved):
            finding = replace(finding, path=outcome.path, line=outcome.line,
                              follow=style_ledger.FollowedDeclaration(finding.path, finding.line, tip))
        elif not isinstance(outcome, style_ledger.DeclarationNotRead | style_ledger.DeclarationInPlace
                            | style_ledger.KeptForOpenBuild):
            counts["other"] += 1
            continue
        # Refill waives a missing file or a moved site only when the declaration step did not read it.
        if isinstance(outcome, style_ledger.DeclarationNotRead) and (
                not cache.blob(tip, finding.path) or sites.destinations((finding,))):
            counts["other"] += 1
            continue
        crate = style_proposals.crate_for(directories, finding.path)
        if (style_proposals.ranked_below_unit(family, crate, scopes)
                and not style_proposals.judged_at_current_file(ledger, finding, tip)):
            category: SplitCategory = ("other" if isinstance(ledger.judged_again_without(finding, definition),
                                                            style_ledger.SupersedingJudgment) else "changed")
        elif finding.path in unsynced:
            category = "changed"
        elif not crate_in_scope(scope, crate):
            category = "other"
        elif finding.path in waits and not exemptions.allows(finding, family):
            category = "structure"
        elif busy.contains(finding.path):
            category = "other"
        elif edits.uncertain(finding) or any(busy.contains(path) for path in edits.of(finding)):
            category = "other"
        else:
            category = "ready"
        counts[category] += 1
    return style_ledger.RecordedSplit(counts["ready"], counts["changed"], counts["structure"], counts["other"], measured_at)


@contextmanager
def split_time_limit(minutes: float) -> Generator[SplitDeadline]:
    if not math.isfinite(minutes) or minutes <= 0:
        raise style_ledger.LedgerError("timeout-minutes must be positive and finite")

    yield SplitDeadline(time.monotonic() + minutes * 60, minutes, time.monotonic)


def measure_split(unit: str, repo: Path, database: Path, measured_at: str,
                  deadline: SplitDeadline) -> style_ledger.RecordedSplit:
    style_ledger.require_split_table(database)
    _ = deadline.remaining_seconds()
    doc = style_document(repo, unit)
    row = next((row for row in unit_worktrees(doc) if row.unit == unit), None)
    if row is None:
        raise style_ledger.LedgerError(f"{unit}: no staff row under {doc}")
    plan = unit_plan_path(unit, row.worktree)
    scope = unit_plan_settings(plan.read_text(), repo).pilot_scope
    _ = deadline.remaining_seconds()
    board = berth_board.read_board(repo)
    if isinstance(board, berth_board.BoardUnavailable):
        raise style_ledger.LedgerError(f"board unavailable: {board.reason}")
    _ = deadline.remaining_seconds()
    cache = style_ledger.GitReadCache(repo)
    with style_ledger.preview_ledger(repo, git_cache=cache) as ledger:
        _ = deadline.remaining_seconds()
        busy = busy_files(repo, doc, ledger, unit, board)
        definitions = {rule.rule_id: rule for rule in rules.load_rules(repo)}
        _ = deadline.remaining_seconds()
        result = classify_split(ledger, unit, doc, unit_base(repo, row.branch), scope, busy, definitions, cache,
                                measured_at)
    _ = deadline.remaining_seconds()
    return result


@dataclass(frozen=True)
class MeasuredSplit:
    database: Path
    split: style_ledger.RecordedSplit


class SplitCounts(TypedDict):
    ready: int
    changed: int
    structure: int
    other: int
    measured_at: str


class SplitMeasured(TypedDict):
    database: str
    split: SplitCounts


class SplitMeasurementFailed(TypedDict):
    error: str


class SplitMeasurementExpired(TypedDict):
    expired: Literal[True]


def keep_split_measurement(unit: str, repo: Path, measured_at: str, deadline: SplitDeadline,
                           caller: IO[bytes], reply: TextIO) -> None:
    """Own the temporary files until the scan ends or the caller exits."""
    from scripts.lib import build_folders
    from scripts.style.worker_group import worker_group

    try:
        _ = deadline.remaining_seconds()
        with build_folders.temporary_build_folder(build_folders.UniqueBuildFolder("style-split-")) as directory:
            def work() -> None:
                os.environ["TMPDIR"] = str(directory)
                tempfile.tempdir = str(directory)
                result: dict[str, object]
                try:
                    location = style_ledger.ledger_location(repo)
                    database = location.database.resolve()
                    recorded = measure_split(unit, location.repo, database, measured_at, deadline)
                    result = {"database": str(database), "split": asdict(recorded)}
                except SplitTimedOut:
                    result = {"expired": True}
                except Exception as error:
                    result = {"error": str(error)}
                json.dump(result, reply)
                reply.flush()

            with worker_group(work) as worker:
                ready, _, _ = select.select([caller, worker.ended], [], [], deadline.remaining_seconds())
                if not ready:
                    raise deadline.timeout_error()
    except SplitTimedOut:
        # The worker has stopped, so only the keeper can write the reply.
        _ = reply.seek(0)
        _ = reply.truncate()
        json.dump({"expired": True}, reply)
        reply.flush()


def bounded_split_measurement(unit: str, repo: Path, measured_at: str, deadline: SplitDeadline) -> MeasuredSplit:
    """Bound the read-only scan, including the Git lookup for the final write."""
    _ = deadline.remaining_seconds()
    with tempfile.TemporaryFile(mode="w+t") as reply:
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as caller, os.fdopen(write_fd, "wb") as alive:
            keeper = os.fork()
            if keeper == 0:
                try:
                    alive.close()
                    os.setsid()
                    keep_split_measurement(unit, repo, measured_at, deadline, caller, reply)
                except Exception as error:
                    _ = reply.seek(0)
                    _ = reply.truncate()
                    json.dump({"error": str(error)}, reply)
                    reply.flush()
                finally:
                    os._exit(0)
            caller.close()
            _ = os.waitpid(keeper, 0)
            _ = deadline.remaining_seconds()
        _ = reply.seek(0)
        measured = cast(SplitMeasured | SplitMeasurementFailed | SplitMeasurementExpired, json.load(reply))
        if "expired" in measured:
            raise deadline.timeout_error()
        if "error" in measured:
            raise style_ledger.LedgerError(measured["error"])
        return MeasuredSplit(Path(measured["database"]), style_ledger.RecordedSplit(**measured["split"]))


def split(unit: str, repo: Path, timeout_minutes: float = 90) -> style_ledger.RecordedSplit:
    """Scan a backup copy, then store only a complete split on the original ledger."""
    measured_at = datetime.now(UTC).isoformat()
    with split_time_limit(timeout_minutes) as deadline:
        measured = bounded_split_measurement(unit, repo, measured_at, deadline)
        style_ledger.record_split_at(measured.database, unit, measured.split, deadline=deadline)
    return measured.split


def split_line(unit: str, result: style_ledger.RecordedSplit, minutes: float) -> str:
    return f"{unit}: {result.ready}/{result.changed}/{result.structure}/{result.other} in {minutes:.2f} min"


def refill_outcome(result: NextPhase) -> str:
    match result:
        case PhaseWritten() | PhasesReady():
            return "phase written"
        case Resumed():
            return "resumed"
        case RepairFirst():
            return "repair first"
        case WaitingForMerge():
            return "waiting for merge"
        case WaitingForSync(reason=reason):
            return "waiting for sync" + (f": {reason}" if reason else "")
        case WaitingForStructure(crates):
            return f"waiting for structure: {', '.join(crates)}"
        case MergeStyleBranchFirst() | UnitNeedsSyncedTip():
            return "merge the style branch first"
        case berth_board.BoardUnavailable():
            return "board unavailable"


@report_unit_problems_once()
def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    scan = sub.add_parser("split")
    _ = scan.add_argument("--unit", required=True)
    _ = scan.add_argument("--repo", type=Path, required=True)
    _ = scan.add_argument("--timeout-minutes", type=float, default=90)
    refill = sub.add_parser("next-phase")
    _ = refill.add_argument("--unit", required=True)
    _ = refill.add_argument("--plan", type=Path, required=True)
    _ = refill.add_argument("--repo", type=Path, required=True)
    _ = refill.add_argument("--session-dir", default="")
    ticket_gate = sub.add_parser("gate")
    _ = ticket_gate.add_argument("--repo", type=Path, required=True)
    _ = ticket_gate.add_argument("--ticket", required=True)
    verification = sub.add_parser("verify")
    _ = verification.add_argument("--repo", type=Path, required=True)
    _ = verification.add_argument("--ticket", required=True)
    checkpoint = sub.add_parser("checkpoint")
    _ = checkpoint.add_argument("--repo", type=Path, required=True)
    _ = checkpoint.add_argument("--ticket", required=True)
    _ = checkpoint.add_argument("--session-dir", required=True)
    _ = checkpoint.add_argument("--phase", required=True)
    _ = checkpoint.add_argument("--message-file", type=Path, required=True)
    queue = sub.add_parser("queue")
    _ = queue.add_argument("--repo", type=Path, required=True)
    _ = queue.add_argument("--unit")
    ticket_widen = sub.add_parser("widen")
    _ = ticket_widen.add_argument("--repo", type=Path, required=True)
    _ = ticket_widen.add_argument("--ticket", required=True)
    _ = ticket_widen.add_argument("--files", nargs="+", required=True)
    _ = ticket_widen.add_argument("--reason", required=True)
    _ = ticket_widen.add_argument("--by", required=True)
    _ = ticket_widen.add_argument("--session-dir", default="")
    args = cast(PlanArguments, parser.parse_args(argv))
    if args.command == "split":
        began = time.monotonic()
        try:
            result = split(args.unit, args.repo, args.timeout_minutes)
        except Exception as error:
            print(f"split {args.unit}: {error}", file=sys.stderr)
            return 1
        print(split_line(args.unit, result, (time.monotonic() - began) / 60))
        return 0
    try:
        if args.command == "checkpoint":
            print(publish_checkpoint(args.repo, args.ticket, Path(args.session_dir), args.phase, args.message_file.read_text()))
            return 0
        if args.command == "gate":
            return gate(args.repo, args.ticket)
        if args.command == "verify":
            return verify_ticket(args.repo, args.ticket)
        if args.command == "widen":
            widen(args.repo, args.ticket, tuple(args.files), args.reason, args.by, session_dir=args.session_dir)
            return 0
        if args.command == "queue":
            board = berth_board.read_board(args.repo)
            if isinstance(board, berth_board.BoardUnavailable):
                print(f"board unavailable: {board.reason}")
                return 4
            with style_ledger.open_ledger(args.repo) as ledger:
                doc = style_document(args.repo, args.unit or "")
                busy = busy_files(args.repo, doc, ledger, args.unit or "", board)
                settings = family_plan_settings(doc, args.repo, unit=args.unit or "")
                scopes = family_pilot_scopes(doc, args.repo)
                config = style_config.read_config(doc)
                cells = tuple(ledger.cells())
                for row in unit_worktrees(doc):
                    if args.unit and args.unit != row.unit:
                        continue
                    assignment = next((item for item in config.assignments if item.unit == row.unit), None)
                    if assignment is None:
                        continue
                    if style_config.refill_selection() == style_config.ReaderSource.RUST:
                        for line in _rust_queue_lines(ledger, row, doc, args.repo, board, staff.snapshot()):
                            print(line)
                        continue
                    options = settings[assignment.families[0]]
                    base = unit_base(args.repo, row.branch)
                    definitions = {rule.rule_id: rule for rule in rules.load_rules(args.repo)}
                    for ticket in ranked_candidates(args.repo, ledger, busy, assignment.families, options.pilot_scope,
                                                    scopes, base, options.first_files, definitions, cells):
                        print(f"{row.unit}: {ticket.kind} {ticket.crate} {ticket.rule or ','.join(ticket.rules)} — {len(ticket.files)} files: {', '.join(ticket.files)}")
            return 0
        result = (next_phase(args.unit, args.plan, args.repo, Path(args.session_dir)) if args.session_dir
                  else next_phase(args.unit, args.plan, args.repo))
        outcome = refill_outcome(result)
        times = style_next_adapter.next_stage_times.get()
        if times is None:
            style_ledger.record_refill(args.repo, args.unit, outcome)
        else:
            times.call("publication", style_ledger.record_refill, args.repo, args.unit, outcome)
        # Catalog warnings still apply when a read can start immediately.
        if isinstance(result, PhaseWritten | PhasesReady | WaitingForSync | WaitingForStructure):
            unclassified = result.unclassified
        else:
            unclassified = 0
        if unclassified:
            print(f"unclassified: {unclassified} rules — pull nate_style", file=sys.stderr)
        if isinstance(result, WaitingForSync | WaitingForMerge | WaitingForStructure | MergeStyleBranchFirst) and result.families:
            print("no available work: " + ", ".join(f"{item.family} {' '.join(item.reason.split())}" for item in result.families))
        match result:
            case PhasesReady(written, resumed):
                for ticket_id in resumed:
                    print(f"resume {ticket_id}")
                for ticket_id in written:
                    print(f"phase written: {ticket_id}")
                return 0
            case PhaseWritten(ticket_id):
                print(f"phase written: {ticket_id}")
            case Resumed(ticket_id):
                print(f"resume {ticket_id}")
            case RepairFirst():
                print("repair first")
            case WaitingForMerge(ticket_id, checkpoint, reason):
                print(f"waiting for merge: {ticket_id} checkpointed at {checkpoint[:7]}" + (f"; {reason}" if reason else ""))
                return 5
            case berth_board.BoardUnavailable(reason):
                print(f"board unavailable: {reason}")
                return 4
            case WaitingForSync(_, reason):
                print("waiting for sync" + (f": {reason}" if reason else ""))
                return 3
            case WaitingForStructure(crates, _):
                print(f"waiting for structure: {', '.join(crates)}")
                return 3
            case UnitNeedsSyncedTip(unit_tip, synced_tip):
                print(f"merge the style branch first: unit tip {unit_tip[:7]} is behind the synced tip {synced_tip[:7]}")
                return 6
            case MergeStyleBranchFirst(cell_count, unit_tip, style_branch):
                print(f"merge the style branch first: {cell_count} cell{'' if cell_count == 1 else 's'} judged at {unit_tip[:7]} "
                      + f"wait for {style_branch.removeprefix('refs/heads/')}")
                return 6
        return 0
    except (OSError, ValueError, Refusal, sqlite3.Error) as error:
        print(f"style_plan: {error}", file=sys.stderr)
        return 2


class PlanArguments(argparse.Namespace):
    command: str = ""
    ticket: str = ""
    repo: Path = Path()
    unit: str = ""
    plan: Path = Path()
    files: list[str] = []
    reason: str = ""
    by: str = ""
    session_dir: str = ""
    phase: str = ""
    message_file: Path = Path()
    timeout_minutes: float = 90


if __name__ == "__main__":
    if sys.argv[1:2] == ["next-phase"] and os.environ.get(style_stage_times.STAGE_DIRECTORY):
        with style_next_adapter.record_next_phase(time.monotonic()):
            raise SystemExit(main(sys.argv[1:]))
    raise SystemExit(main(sys.argv[1:]))
