"""Read an approved rename finding and decide whether its change is in a file.

Check both names under the parent of an item rename.
Use the target enum body to check a variant when another scope uses the old name.
Return NoAppliedCheck when the scan cannot prove where the file declares a name.

Local binding proofs compare original and edited token streams. They locate each declaration, exclude shadowed
scopes, and account for each changed use, including struct shorthand and format captures.

A file rename finding moves one module file to a sibling file. Its check reads which of the two files is there: it is
AppliedInCode when only the new file is, RenameNotApplied when only the old file is, and NoAppliedCheck otherwise. It is
NoAppliedCheck too when a folder of child modules is at either name, because a person moves that folder.
"""

from __future__ import annotations

import re
import posixpath
import hashlib
import tomllib
from collections.abc import Callable, Iterable, Mapping
from enum import Enum
from dataclasses import dataclass
from typing import cast
from pathlib import Path, PurePosixPath

from scripts.style import finding_sites
from scripts.style import style_footprint
from scripts.style.declarations import ITEM_KEYWORDS, type_path

def module_name(file: str) -> str:
    """Return the folder name for mod.rs, or the file stem for another module file."""
    path = PurePosixPath(file)
    return path.parent.name if path.name == "mod.rs" else path.stem


@dataclass(frozen=True)
class DefaultModulePath:
    """The file module has no path attribute."""


@dataclass(frozen=True)
class LiteralModulePath:
    """One plain path string belongs to a file module item."""

    value: str


@dataclass(frozen=True)
class UncertainDeclarationPath:
    """The module's path attribute can name any module file."""


@dataclass(frozen=True)
class ModuleDeclaration:
    """A module item has a name, enclosing inline module names, and a path form."""

    name: str
    scope: tuple[str, ...]
    path: DefaultModulePath | LiteralModulePath | UncertainDeclarationPath


@dataclass(frozen=True)
class ModuleDeclarations:
    """The module declarations used to find a module file's owners."""

    declarations: tuple[ModuleDeclaration, ...]

    def declares(self, path: str, module: style_footprint.CrateModule, parent: tuple[str, ...], file: str) -> bool:
        """Read the kept items for one module file without scanning its owner's text again."""
        name, filename = module_name(file), PurePosixPath(file).name
        for declaration in self.declarations:
            if isinstance(declaration.path, UncertainDeclarationPath):
                return True
            if isinstance(declaration.path, LiteralModulePath):
                named = declaration.path.value
                if named.rsplit("/", 1)[-1] != filename:
                    continue
                if declaration.scope or posixpath.normpath(str(PurePosixPath(path).parent / named)) == file:
                    return True
            elif (declaration.name == name and not isinstance(module, style_footprint.OutsideCrate)
                  and module + declaration.scope == parent):
                return True
        return False


@dataclass(frozen=True)
class UnreadableDeclarationText:
    """The token scan cannot read this file's declarations."""


# The keywords that declare an item with a name that other names can sit under.
PARENT_KEYWORDS = frozenset({"enum", "struct", "union", "trait", "mod"})
# The macros that make an item name from other tokens or bring in items from another file.
NAME_MACROS = frozenset({"include", "concat_idents", "paste"})
# A relative Rust file path: folders of name characters, then a file whose stem can be a module name.
RUST_FILE = r"(?:[A-Za-z0-9_-]+/)*[A-Za-z_][A-Za-z0-9_]*\.rs"
RUST_FILE_SIDE = re.compile(rf"(?P<quote>`?){RUST_FILE}(?P=quote)")
# A file rename finding's after: each path ends at a space, a mark, the end of a sentence or the end of the text.
FILE_RENAME = re.compile(rf"Rename ({RUST_FILE}) to ({RUST_FILE})(?=$|[\s;,:)]|\.(?:\s|$))")
# A rename of a Rust file at any place in an after, as in `After the moves, rename <a> to <b>.`
ANY_FILE_RENAME = re.compile(rf"(?<![\w/.-])rename ({RUST_FILE}) to {RUST_FILE}", re.IGNORECASE)
RENAME_FILE_PAIR = (
    rf"(?P<old_quote>`?)(?P<old>{RUST_FILE})(?P=old_quote)\s+to\s+"
    + rf"(?P<new_quote>`?)(?P<new>{RUST_FILE})(?P=new_quote)(?=$|[\s;,:)]|\.(?:\s|$))"
)
RENAME_VERB = r"rename\s+(?:(?:the\s+)?(?:companion\s+)?file\s+)?"
SENTENCE_SEPARATOR = r"\s*[.;]\s+"
PAIR_SEPARATOR = r"(?:\s*,\s*(?:(?:and|plus)\s+)?|\s+(?:and|plus)\s+)"
FIRST_FILE_RENAME = re.compile(RENAME_VERB + RENAME_FILE_PAIR, re.IGNORECASE)
NEXT_FILE_RENAME = re.compile(
    rf"(?:{SENTENCE_SEPARATOR}{RENAME_VERB}|{PAIR_SEPARATOR}(?:{RENAME_VERB})?){RENAME_FILE_PAIR}", re.IGNORECASE,
)
REFERENCE_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
RUST_ITEM_TARGET = re.compile(rf"(?:::)?(?:{REFERENCE_NAME}::)*(?:r#)?{REFERENCE_NAME}")
FILE_INSTRUCTION_VERB = re.compile(r"(?:rename|move|relocate)\s+", re.IGNORECASE)
REFERENCE_TARGET = (
    rf"(?:the\s+|all\s+|any\s+|its\s+|both\s+)?(?:"
    + r"(?:parent\s+)?(?:module declarations?|mod(?: declarations?| lines?)?|declarations?)|use/pub use paths?|"
    + r"pub use(?: lines?| paths?)?|(?:caller\s+)?imports?|"
    + rf"(?:(?:two|three|four|five)\s+)?(?:{REFERENCE_NAME}\s+)?re-?export paths?|re-?exports?|"
    + r"path attributes?|tests?|matching test paths?|"
    + r"documentation references?|(?:module\s+)?path references?|"
    + rf"`{RUST_FILE}`|{RUST_FILE}|(?:{REFERENCE_NAME}::)+{REFERENCE_NAME}\s+paths?)(?=$|[\s;,]|\.(?:\s|$))"
)
REFERENCE_UPDATE = re.compile(
    rf"(?:{SENTENCE_SEPARATOR}|{PAIR_SEPARATOR})(?:keep the\s+{REFERENCE_NAME}\s+cluster together and\s+)?"
    + rf"update\s+{REFERENCE_TARGET}(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+){REFERENCE_TARGET})*"
    + rf"(?:\s+in\s+(?:`{RUST_FILE}`|{RUST_FILE}))?(?:\s+crate-wide)?",
    re.IGNORECASE,
)
RENAME_DESCRIPTION = re.compile(
    r"\s+(?:\(the type it holds\)|in the same directory(?: \(the parent already carries any dropped domain prefix\))?)",
    re.IGNORECASE,
)
END_OF_RENAME = re.compile(
    r"(?:\.\s+Preserve any separately proposed extraction before selecting final imports)?\s*\.?", re.IGNORECASE,
)
MOVE_DESTINATION = re.compile(
    rf"(?:^|[.;]\s+)(?:(?:Create|Add) (?:a new file |the file |file )?"
    + rf"|(?:Move|Split|Extract|Place) (?:[^\n.;]|\.(?!\s|$))+? (?:into|to|in) (?:a new file |the file |file )?)"
    + rf"`?({RUST_FILE})`?(?=$|[\s;,:)]|\.(?:\s|$))",
    re.IGNORECASE,
)
# Words after a file rename that name a second file pair: another change.
SECOND_FILE_PAIR = re.compile(rf"{RUST_FILE}\s+to\s+{RUST_FILE}", re.IGNORECASE)
# A move, split or merge of code; a word joined to another with a hyphen, as in `finding-merging`, is a name.
CODE_MOVE = re.compile(r"(?<![\w-])(?:mov(?:e|es|ed|ing)|split(?:s|ting)?|merg(?:e|es|ed|ing))(?![\w-])", re.IGNORECASE)
# The text between the start of a clause and a move word: a mark or a joining word ends the clause before it.
CLAUSE_START = re.compile(r"[.;:,()]|\b(?:and|but|then)\b", re.IGNORECASE)
# The words right before a move that negate it: `does not move`, `doesn't move`, `cannot move`, `never moves` or
# `without moving`. Only these exact forms count, so any other text names a move and a person decides.
NEGATED_VERB = re.compile(
    r"(?:\b(?:does|do|did|will|shall|must|should|may|can|could|would)\s+not|n't|\bcannot|\bnever|\bwithout)\s*$",
    re.IGNORECASE)
# A `no` that negates the words after it: `no longer`, `no more` and the like do not.
NO_LEAD = r"no(?!\s+(?:longer|more|less|fewer|later|sooner|doubt|matter)\b)"
# A noun that names code.
CODE_NOUN = r"(?:definitions?|items?|types?|behaviou?r|code|functions?|methods?|impls?|tests?|helpers?|facades?|splits?)"
# A clause that is a subject of `no` before its move: `nothing`, `none`, or `no`, at most three words and a noun that
# names code, as in `no existing definition moves`.
NEGATED_SUBJECT = re.compile(rf"\s*(?:nothing|none|{NO_LEAD}(?:\s+[\w-]+){{0,3}}?\s+{CODE_NOUN})\s*", re.IGNORECASE)
# The end of a sentence: `.`, `;` or the end of the text. A comma or a colon can start an exception, so it is not an end.
CLAUSE_END = r"\s*(?:[.;]|$)"
# What follows the move of a negated subject: a place word or the end of the clause, as in `moves into a file`.
SUBJECT_MOVE_END = re.compile(rf"\s+(?:into|out|from|to|between|across|within)\b|{CLAUSE_END}", re.IGNORECASE)
# An object of `no` right after a move, then the end of the clause, as in `move no skipped definitions.`; a place word
# after the object can start an exception, as in `move no helpers into a file except LockError`.
NEGATED_OBJECT = re.compile(rf"\s+{NO_LEAD}(?:\s+[\w-]+){{0,3}}?\s+{CODE_NOUN}{CLAUSE_END}", re.IGNORECASE)
# A clause of `no` and at most three words before a move word that is itself the noun, as in `no additional split`.
NEGATED_NOUN = re.compile(rf"\s*{NO_LEAD}(?:\s+[\w-]+){{0,3}}\s*", re.IGNORECASE)
# What follows a move word that is a noun: a form of `be`, as in `no additional split is introduced`.
NOUN_MOVE_END = re.compile(r"\s+(?:is|are|was|were)\b", re.IGNORECASE)
# The file stems that are their folder's module or a crate root, not a module of their own name.
ROOT_STEMS = frozenset({"mod", "lib", "main"})


@dataclass(frozen=True)
class ApprovedRename:
    """A rename of one item under one parent, and the path the finding names before the parent."""

    qualifier: tuple[str, ...]
    parent: str
    old: str
    new: str


@dataclass(frozen=True)
class NoQualifiedRename:
    """The finding does not rename one item under one parent: a type or restructure finding, or a rename with no such pair."""


@dataclass(frozen=True)
class FileRename:
    """A rename of one module file to a sibling file, as paths from the repository root."""

    old: str
    new: str

    @property
    def old_stem(self) -> str:
        return PurePosixPath(self.old).stem

    @property
    def new_stem(self) -> str:
        return PurePosixPath(self.new).stem

    @property
    def module_folders(self) -> tuple[str, str]:
        """The folders that hold the child modules of the old file and of the new file."""
        return self.old.removesuffix(".rs"), self.new.removesuffix(".rs")


@dataclass(frozen=True)
class NoFileRename:
    """The finding does not rename one module file.

    Its after does not start with `Rename <a> to <b>`, its path does not end with <a>, the two files are not sibling
    module files with different names that are not Rust keywords, or the rest of its after names another change.
    """


@dataclass(frozen=True)
class UnparsedFileRenames:
    """The parser cannot establish the kind or scope of the rename."""


@dataclass(frozen=True)
class ItemRename:
    """A pair that changes one Rust item or binding name."""

    pair: ApprovedRename | BindingRename


@dataclass(frozen=True)
class FileRenamePlan:
    """One or more moves from a complete file rename instruction."""

    first: FileRename
    companions: tuple[FileRename, ...] = ()

    @property
    def moves(self) -> tuple[FileRename, ...]:
        return (self.first, *self.companions)


@dataclass(frozen=True)
class MissingFile:
    """Nothing is at the path in the code that is read."""


@dataclass(frozen=True)
class Folder:
    """A folder is at the path in the code that is read."""


# Reads one path of the code a check looks at, relative to the repository root: a file's bytes, a folder or nothing.
FileReader = Callable[[str], bytes | Folder | MissingFile]


@dataclass(frozen=True)
class AppliedInCode:
    """No identifier of the file is the old name, and the file declares the new name under its parent.

    For a file rename, the old file is gone and the new file is there.
    For a binding rename, its declaration and every visible use have the approved name without a collision.
    """


@dataclass(frozen=True)
class AppliedInlineModuleRename(AppliedInCode):
    """The recorded inline module and its references in the file have the new name."""

    pair: ApprovedRename
    parent_modules: tuple[str, ...] = ()


@dataclass(frozen=True)
class RenameNotApplied:
    """No identifier of the file is the new name, and the file still declares the old name under its parent.

    For a file rename, the old file at path is there and the new file is not.
    For a binding rename, no approved edit is in its located scope.
    """

    path: str


@dataclass(frozen=True)
class NoAppliedCheck:
    """The code cannot show whether the change is in, so a person checks it.

    The finding is not a qualified rename, its file holds both names or neither, a macro of the file can make names,
    or the scan does not find with certainty the one name it holds declared under the parent. For a file rename, both
    files or neither are there, or a folder of child modules is at the old or the new name.
    """

    kind: str


@dataclass(frozen=True)
class BindingRename:
    """One approved local name pair, located by the finding's original line and text."""

    line: int
    text: str
    old: str
    new: str


@dataclass(frozen=True)
class NonLocalReferenceCompanion:
    """Neither the source nor the recorded site names this pair; it grants no local edit approval."""


@dataclass(frozen=True)
class NoBindingRename:
    """The finding does not specify exactly one unqualified identifier pair."""


@dataclass(frozen=True)
class PatternSite:
    """A binding pattern's token interval and the intervals where its bindings are visible."""

    kind: str
    start: int
    end: int
    ranges: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class BindingScope:
    """A located declaration and its visible token intervals, excluding shadowing declarations and their uses."""

    kind: str
    declaration: int
    ranges: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class NoBindingScope:
    """Why a finding cannot be located as exactly one local binding."""

    reason: str


@dataclass(frozen=True)
class OuterBindingBlocked(NoBindingScope):
    """The requested name already binds an enclosing value visible at the declaration."""

    name: str
    line: int
    text: str


@dataclass(frozen=True)
class NoOuterBindingBlock:
    """No enclosing binding prevents this requested name."""


@dataclass(frozen=True)
class OuterBindingUnproved(NoBindingScope):
    """The item cannot prove absence of the wanted identifier or generated bindings."""

    line: int = 0
    text: str = ""


AppliedCheck = AppliedInCode | RenameNotApplied | NoAppliedCheck | OuterBindingBlocked | OuterBindingUnproved


@dataclass(frozen=True)
class BindingProof:
    """Per-binding results, refusal reasons, whole-edit coverage and original-to-edited token line locations."""

    checks: Mapping[BindingRename, AppliedCheck]
    refusals: Mapping[BindingRename, str]
    explained: bool
    line_map: Mapping[int, int]


@dataclass(frozen=True)
class CommentRename:
    """One exact identifier mention in a comment, at source character offsets."""

    start: int
    end: int
    replacement: str


@dataclass(frozen=True)
class BindingComments:
    """Mechanical comment edits and the enclosing parameter function, when present."""

    edits: tuple[CommentRename, ...]
    indexes: frozenset[int]
    functions: tuple[str, ...]


@dataclass(frozen=True)
class _SourceComment:
    start: int
    end: int
    gap: int
    text: str


def identifier_mentions(text: str, name: str) -> tuple[tuple[int, int], ...]:
    """Case-exact whole identifiers, excluding components of paths, filenames and kebab words."""
    return tuple(match.span() for match in re.finditer(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])", text)
                 if text[max(0, match.start() - 1):match.start()] not in {"/", "\\", "-"}
                 if not re.search(r"(?:[A-Za-z0-9_][-./\\]|::)$", text[max(0, match.start() - 2):match.start()])
                 and not re.match(r"(?:[-./\\][A-Za-z0-9_]|::)", text[match.end():]))


def backtick_mentions(text: str, name: str) -> tuple[tuple[int, int], ...]:
    """Whole identifier mentions inside Markdown code spans, including intra-doc code links."""
    code = tuple(match.span(2) for match in re.finditer(r"(`+)(.*?)\1", text, re.DOTALL))
    return tuple((start, end) for start, end in identifier_mentions(text, name)
                 if any(left <= start and end <= right for left, right in code))


def _source_comments(source: str, spans: tuple[style_footprint.TokenSpan, ...]) -> tuple[_SourceComment, ...]:
    """Read only token gaps: strings and character literals can never become comments."""
    result: list[_SourceComment] = []
    for gap, (begin, finish) in enumerate(zip((0, *(span.end for span in spans)),
                                            (*(span.start for span in spans), len(source)), strict=True)):
        cursor = begin
        while cursor < finish:
            start = cursor
            if source.startswith("//", cursor):
                newline = source.find("\n", cursor, finish)
                cursor = finish if newline < 0 else newline
            elif source.startswith("/*", cursor):
                cursor += 2
                depth = 1
                while cursor < finish and depth:
                    if source.startswith("/*", cursor):
                        depth += 1
                        cursor += 2
                    elif source.startswith("*/", cursor):
                        depth -= 1
                        cursor += 2
                    else:
                        cursor += 1
            else:
                cursor += 1
                continue
            result.append(_SourceComment(start, cursor, gap, source[start:cursor]))
    return tuple(result)


def binding_rename(kind: str, before: str, after: str, line: int, text: str) -> BindingRename | NoBindingRename:
    """Read a bare name pair or a token-preserving snippet with exactly one distinct identifier replacement."""
    old, new = style_footprint.tokens(before), style_footprint.tokens(after)
    if kind != "rename" or len(old) != len(new) or any(token.value == "::" for token in (*old, *new)):
        return NoBindingRename()
    pairs = {(a.value, b.value) for a, b in zip(old, new) if a != b}
    if len(pairs) != 1:
        return NoBindingRename()
    previous, replacement = pairs.pop()
    if not all(style_footprint.IDENTIFIER.fullmatch(name) and not name.startswith("r#")
               and name not in style_footprint.RUST_KEYWORDS for name in (previous, replacement)):
        return NoBindingRename()
    return BindingRename(line, text, previous, replacement)



@dataclass(frozen=True)
class RenameDeclaration:
    """The finding's declaration token, with lexical ranges for comment and capture guards."""

    offset: int
    scope: BindingScope


def refactor_rename(kind: str, before: str, after: str, line: int, text: str) -> BindingRename | NoBindingRename:
    """One identifier replacement, including qualified fields and raw identifiers; no type/restructure edits."""
    old, new = style_footprint.tokens(before), style_footprint.tokens(after)
    if kind != "rename" or len(old) != len(new):
        return NoBindingRename()
    pairs = {(a.value, b.value) for a, b in zip(old, new) if a != b}
    if len(pairs) != 1:
        return NoBindingRename()
    previous, replacement = pairs.pop()
    if not all(style_footprint.IDENTIFIER.fullmatch(name) and name not in style_footprint.RUST_KEYWORDS
               for name in (previous, replacement)):
        return NoBindingRename()
    return BindingRename(line, text, previous, replacement)


def rename_declaration(source: str, rename: BindingRename) -> RenameDeclaration | NoBindingScope:
    """Locate syntax only. Rust-analyzer owns reference resolution and the rename edit."""
    try:
        scan = _BindingScan(source)
    except style_footprint.UnreadableTokenSpans as error:
        return NoBindingScope(str(error))
    return scan.declaration(rename)


def rename_admission(source: str, rename: BindingRename) -> RenameDeclaration | NonLocalReferenceCompanion | OuterBindingBlocked | OuterBindingUnproved:
    """A local rename's policy admission, separate from locating syntax for reference proofs."""
    try:
        scan = _BindingScan(source)
    except style_footprint.UnreadableTokenSpans as error:
        return OuterBindingUnproved("target tokens unread: " + str(error), rename.line, rename.text)
    declaration = scan.declaration_on_line(rename, rename.line)
    if isinstance(declaration, NoBindingScope) or not (
            0 < rename.line <= len(source.splitlines())
            and source.splitlines()[rename.line - 1].strip() == rename.text.strip()):
        # Stale text cannot suppress local admission. The coordinate probe only
        # identifies the target kind; it never proves the old edit applied.
        names = {rename.old.removeprefix("r#"), rename.new.removeprefix("r#")}
        site_names = {token.value.removeprefix("r#") for token in style_footprint.tokens(rename.text)
                      if token.kind == "identifier"}
        # Reuse the file-name proof's absence guarantee for a descriptive
        # reference companion: it owns neither identifier here. Expansion or an
        # unread/empty source cannot establish that nonlocal classification.
        if (scan.words and not scan.macros and not style_footprint.attribute_spans(scan.words)
                and not style_footprint.holds_glob_use(scan.words)
                and not names.intersection(scan.plain_words) and not names.intersection(site_names)):
            return NonLocalReferenceCompanion()
        coordinate = scan.declaration_on_line(rename, rename.line)
        if isinstance(coordinate, RenameDeclaration):
            if coordinate.scope.kind in {"field", "variant", "item"}:
                return coordinate
            disposition = scan.outer_binding(coordinate.scope, rename.new)
            if isinstance(disposition, OuterBindingBlocked | OuterBindingUnproved):
                return disposition
        reason = (declaration.reason if isinstance(declaration, NoBindingScope) and 0 < rename.line <= len(source.splitlines())
                  and source.splitlines()[rename.line - 1].strip() == rename.text.strip() else "finding text is absent")
        return OuterBindingUnproved(reason, rename.line, rename.text)
    disposition = scan.outer_binding(declaration.scope, rename.new)
    return disposition if isinstance(disposition, OuterBindingBlocked | OuterBindingUnproved) else declaration


class RenameAdmissionPurpose(Enum):
    REVIEW_APPLIED_EDIT = "review applied edit"
    EXECUTE_PENDING_EDIT = "execute pending edit"


@dataclass(frozen=True)
class MappedLocalRename:
    """The unique anchored item/declaration and its completely explained token mapping."""

    declaration: RenameDeclaration
    item_identity: tuple[str, ...]
    anchor_position: int
    tokens: tuple[tuple[int, int], ...]


def current_rename_admission(source: str, rename: BindingRename, original: str, *,
                             companions: tuple[BindingRename, ...] = ()) -> RenameDeclaration | NonLocalReferenceCompanion | OuterBindingBlocked | OuterBindingUnproved:
    """Syntax-level fixture adapter; production admission additionally requires ledger authority."""
    result = _map_current_rename(source, rename, original, companions=companions)
    return result.declaration if isinstance(result, MappedLocalRename) else result


def _map_current_rename(source: str, rename: BindingRename, original: str, *,
                             companions: tuple[BindingRename, ...] = (),
                             purpose: RenameAdmissionPurpose = RenameAdmissionPurpose.REVIEW_APPLIED_EDIT) -> MappedLocalRename | RenameDeclaration | NonLocalReferenceCompanion | OuterBindingBlocked | OuterBindingUnproved:
    """Inspect current bytes, undoing only aligned edits of this binding and its reads.

    Original bytes locate and identify edits; they never replace the current item.
    Any edit unexplained by the binding and its approved companions makes reversal unproved.
    """
    # The coordinate belongs to the recorded source. Never let an identical
    # line elsewhere in the current file stand in for this declaration.
    admission = rename_admission(source, rename)
    if not original:
        return admission
    try:
        scan = _BindingScan(source)
        previous = _BindingScan(original)
    except style_footprint.UnreadableTokenSpans:
        return OuterBindingUnproved("target tokens unread", rename.line, rename.text)
    old_declaration = previous.declaration_on_line(rename, rename.line)
    if isinstance(old_declaration, NoBindingScope):
        classified = rename_admission(original, rename)
        if isinstance(classified, NonLocalReferenceCompanion):
            return classified
        return OuterBindingUnproved(old_declaration.reason, rename.line, rename.text)
    if old_declaration.scope.kind in {"field", "variant", "item"}:
        return old_declaration
    old_scope = old_declaration.scope
    old_items = finding_sites.SourceSites(original).item_reading
    items = finding_sites.SourceSites(source).item_reading
    if isinstance(old_items, finding_sites.UnreadableSourceItems) or isinstance(items, finding_sites.UnreadableSourceItems):
        return OuterBindingUnproved("recorded containing item unread", rename.line, rename.text)
    enclosing = [item for item in old_items if item.token_start <= old_scope.declaration < item.token_end]
    if not enclosing:
        return OuterBindingUnproved("target has no established containing item", rename.line, rename.text)
    old_item = max(enclosing, key=lambda item: item.token_start)
    matches = [item for item in items if item.identity == old_item.identity]
    if len(matches) != 1 or any(sum(other.identity == item.identity for other in old_items) != 1
                                or sum(other.identity == item.identity for other in items) != 1 for item in enclosing):
        return OuterBindingUnproved("recorded item path is not unique in current source", rename.line, rename.text)
    item = matches[0]
    old_body, body = old_item.body_reading, item.body_reading
    if isinstance(old_body, finding_sites.UnreadItemBody) or isinstance(body, finding_sites.UnreadItemBody):
        # Local admission needs both read bodies before it can identify the rename's edits.
        return OuterBindingUnproved("containing item body unread", rename.line, rename.text)
    old_start, start = old_item.token_start, item.token_start
    pairs = frozenset((pair.old, pair.new) for pair in (rename, *companions))

    def align_region(a: int, b: int) -> tuple[bool, tuple[_BindingEdit, ...], dict[int, int]]:
        before = _BindingScan(original[previous.spans[a].start:previous.spans[old_body.tokens.stop - 1].end])
        after = _BindingScan(source[scan.spans[b].start:scan.spans[body.tokens.stop - 1].end])
        return _binding_alignment(before, after, pairs)

    aligned, edits, locations = align_region(old_start, start)
    if not aligned and old_scope.declaration in old_body.tokens:
        # A later signature change stays visible to policy admission. Only an
        # exactly aligned item body may map the recorded declaration through it.
        old_start, start = old_body.tokens.start, body.tokens.start
        if start >= body.tokens.stop or old_start >= old_body.tokens.stop:
            return OuterBindingUnproved("recorded declaration position is not proved", rename.line, rename.text)
        aligned, edits, locations = align_region(old_start, start)
    if not aligned:
        reason = admission.reason if isinstance(admission, OuterBindingUnproved) else "current rename's own edits cannot be identified exactly"
        return OuterBindingUnproved(reason, rename.line, rename.text)
    # Alignment tracks the field. Admission tracks the binding in an expanded field.
    expansions = {edit.before: edit.after for edit in edits
                  if edit.form == "shorthand" and edit.after == locations[edit.before] + 2}
    declaration_index = old_scope.declaration - old_start
    restored_position = locations.get(declaration_index, -1)
    locations.update(expansions)
    mapped = locations.get(declaration_index, -1)
    scope = scan.scope_at(start + mapped) if mapped >= 0 else NoBindingScope("declaration has no current token")
    if isinstance(scope, NoBindingScope) or scope.kind != old_scope.kind:
        return OuterBindingUnproved("recorded declaration position is not proved", rename.line, rename.text)
    if (purpose is RenameAdmissionPurpose.EXECUTE_PENDING_EDIT
            and scan.words[scope.declaration].removeprefix("r#") != rename.old.removeprefix("r#")):
        return OuterBindingUnproved("recorded declaration no longer has the old name", rename.line, rename.text)
    declaration = RenameDeclaration(scan.spans[scope.declaration].start, scope)
    mapped_tokens = tuple((previous.spans[old_start + old].start, scan.spans[start + new].start)
                          for old, new in sorted(locations.items()))
    mapping = MappedLocalRename(declaration, old_item.identity, old_declaration.offset, mapped_tokens)
    if scan.unread_binding(scope, rename) or previous.unread_binding(old_scope, rename):
        return OuterBindingUnproved("current rename edits have unread binding visibility", rename.line, rename.text)
    replacements: list[tuple[int, int, str]] = []
    for edit in edits:
        before, after = old_start + edit.before, start + edit.after
        if (edit.old, edit.new) != (rename.old, rename.new) or not _contains(old_scope.ranges, before):
            continue
        if edit.form == "capture" and before in previous.formats and after in scan.formats and _contains(scope.ranges, after):
            # Alignment already proved each capture and every surrounding byte.
            # Undo only this pair's capture spans, leaving companion edits intact.
            span = scan.spans[after]
            for begin, finish in _captures(span.token.value):
                if span.token.value[begin:finish] == edit.new:
                    replacements.append((span.start + begin, span.start + finish, edit.old))
            continue
        if (edit.before in expansions and previous.shorthand(before)
                and _contains(scope.ranges, after) and scan.name_word(after)):
            # Keep the field and any comments. Remove only the colon and the value.
            for token in scan.spans[after - 1:after + 1]:
                replacements.append((token.start, token.end, ""))
            continue
        if (edit.form != "name" or not _contains(scope.ranges, after) or not previous.name_word(before) or not scan.name_word(after)
                or previous.shorthand(before) or scan.shorthand(after)):
            return OuterBindingUnproved("current rename's own edits cannot be identified exactly", rename.line, rename.text)
        span = scan.spans[after]
        replacements.append((span.start, span.end, edit.old))
    if not replacements and scan.words[scope.declaration] == rename.old:
        disposition = scan.outer_binding(scope, rename.new)
        if isinstance(disposition, OuterBindingBlocked | OuterBindingUnproved):
            return disposition
        if not (0 < rename.line <= len(original.splitlines()) and original.splitlines()[rename.line - 1].strip() == rename.text.strip()):
            return OuterBindingUnproved("finding text is absent", rename.line, rename.text)
        return mapping
    if not any(start == declaration.offset for start, _, _ in replacements):
        return OuterBindingUnproved("current rename's declaration edit is not proved", rename.line, rename.text)
    restored = source
    for begin, finish, replacement in sorted(set(replacements), reverse=True):
        restored = restored[:begin] + replacement + restored[finish:]
    restored_scan = _BindingScan(restored)
    restored_scope = scope
    if declaration_index in expansions:
        restored_scope = restored_scan.scope_at(start + restored_position)
        if isinstance(restored_scope, NoBindingScope) or restored_scope.kind != old_scope.kind:
            return OuterBindingUnproved("recorded declaration position is not proved", rename.line, rename.text)
    disposition = restored_scan.outer_binding(restored_scope, rename.new)
    if isinstance(disposition, OuterBindingBlocked | OuterBindingUnproved):
        return disposition
    if not (0 < rename.line <= len(original.splitlines()) and original.splitlines()[rename.line - 1].strip() == rename.text.strip()):
        return OuterBindingUnproved("finding text is absent", rename.line, rename.text)
    return mapping


@dataclass(frozen=True)
class AnchoredRenameSource:
    """Bytes at the authoritative judgment/follow coordinate, never a build comparison base."""

    commit: str
    path: str
    line: int
    source: str


@dataclass(frozen=True)
class RenameAnchorUnavailable:
    reason: str = "no judging ticket for source anchor"


@dataclass(frozen=True)
class CurrentRenameSourceUnavailable:
    reason: str = "current source file is missing"


@dataclass(frozen=True)
class AdmittedLocalRename:
    """An anchored local declaration mapped and admitted against one exact current snapshot.

    Only admit_anchored_rename constructs this capability. It cannot authorize another
    finding version, pair, path or source snapshot. Applied-check evidence is separate.
    """

    finding_version: str
    rename: BindingRename
    anchor: AnchoredRenameSource
    item_identity: tuple[str, ...]
    declaration_position: int
    current_path: str
    source_fingerprint: str
    edit_mapping: tuple[tuple[int, int], ...]

    def covers(self, version: str, rename: BindingRename, path: str, source: str) -> bool:
        return (self.finding_version == version and self.rename == rename and self.current_path == path
                and self.source_fingerprint == hashlib.sha256(source.encode()).hexdigest())


RenameAdmission = AdmittedLocalRename | NonLocalReferenceCompanion | OuterBindingBlocked | OuterBindingUnproved


def admit_anchored_rename(authority: AnchoredRenameSource | RenameAnchorUnavailable, version: str,
                          rename: BindingRename, path: str, source: str | CurrentRenameSourceUnavailable, *,
                          companions: tuple[BindingRename, ...] = (),
                          purpose: RenameAdmissionPurpose = RenameAdmissionPurpose.REVIEW_APPLIED_EDIT) -> RenameAdmission:
    """Classify only at the authoritative anchor and admit only mapped current bytes."""
    if isinstance(authority, RenameAnchorUnavailable):
        return OuterBindingUnproved(authority.reason, rename.line, rename.text)
    anchored = BindingRename(authority.line, rename.text, rename.old, rename.new)
    if authority.path != path:
        return OuterBindingUnproved("current path has no proved follow from source anchor", rename.line, rename.text)
    try:
        previous = _BindingScan(authority.source)
        declaration = previous.declaration_on_line(anchored, authority.line)
    except style_footprint.UnreadableTokenSpans:
        return OuterBindingUnproved("source anchor tokens unread", rename.line, rename.text)
    if isinstance(declaration, NoBindingScope):
        classified = rename_admission(authority.source, anchored)
        if isinstance(classified, NonLocalReferenceCompanion):
            return classified
        return OuterBindingUnproved(declaration.reason, rename.line, rename.text)
    if declaration.scope.kind in {"field", "variant", "item"}:
        return NonLocalReferenceCompanion()
    if isinstance(source, CurrentRenameSourceUnavailable):
        return OuterBindingUnproved(source.reason, rename.line, rename.text)
    admitted = _map_current_rename(source, anchored, authority.source, companions=companions, purpose=purpose)
    if isinstance(admitted, OuterBindingBlocked | OuterBindingUnproved):
        return admitted
    if not isinstance(admitted, MappedLocalRename):
        return OuterBindingUnproved("anchored local target has no proved current declaration", rename.line, rename.text)
    return AdmittedLocalRename(version, rename, authority, admitted.item_identity, admitted.anchor_position, path,
                               hashlib.sha256(source.encode()).hexdigest(), admitted.tokens)


@dataclass(frozen=True)
class DistinctPatternBindings:
    """The proposed name duplicates no binding in this pattern or parameter list."""


@dataclass(frozen=True)
class PatternBindingCollision:
    name: str
    line: int

    @property
    def reason(self) -> str:
        return f"new name {self.name!r} is already a binding in the same pattern or parameter list at line {self.line}"


def pattern_binding_check(source: str, declaration: RenameDeclaration,
                          rename: BindingRename) -> DistinctPatternBindings | PatternBindingCollision:
    scan = _BindingScan(source)
    scope = declaration.scope
    owners = [site for site in scan.sites if site.start <= scope.declaration < site.end
              and scan.binding_word(site, scope.declaration, rename.old, raw=True)]
    siblings = [site for site in scan.sites if site in owners or any(
        site.kind == owner.kind and owner.kind in {"fn parameter", "closure"}
        and site.ranges[-1] == owner.ranges[-1] for owner in owners)]
    for site in siblings:
        for i in range(site.start, site.end):
            if scan.binding_word(site, i, rename.new, raw=True):
                return PatternBindingCollision(rename.new, scan.tokenized.lines[i])
    return DistinctPatternBindings()


def refactor_comments(source: str, declaration: RenameDeclaration, rename: BindingRename) -> BindingComments:
    """Mechanical identifier mentions in the declaration's comments, including prose."""
    scan = _BindingScan(source)
    comments = scan.binding_comments(declaration.scope, rename)
    if isinstance(comments, BindingComments):
        return comments
    indexes = {i for i, comment in enumerate(scan.comments)
               if any(start <= comment.gap <= end for start, end in declaration.scope.ranges)}
    if declaration.scope.kind in {"fn parameter", "field", "variant", "item"}:
        start = min(a for a, _ in declaration.scope.ranges)
        indexes.update(i for i, comment in enumerate(scan.comments)
                       if style_footprint.outer_doc(comment.text) and start - 3 <= comment.gap <= declaration.scope.declaration)
    edits = tuple(CommentRename(comment.start + a, comment.start + b, rename.new)
                  for i, comment in enumerate(scan.comments) if i in indexes
                  for a, b in identifier_mentions(comment.text, rename.old))
    return BindingComments(edits, frozenset(indexes), ())


def _contains(ranges: tuple[tuple[int, int], ...], index: int) -> bool:
    return any(start <= index < end for start, end in ranges)


class _BindingScan:
    """The delimiter and pattern facts shared by all rename checks on one original file."""

    def __init__(self, source: str) -> None:
        self.source: str = source
        self.tokenized: style_footprint.TokenizedText = style_footprint.tokenized_text(source)
        self.words: tuple[str, ...] = tuple(token.value for token in self.tokenized.tokens)
        self.plain_words: tuple[str, ...] = tuple(word.removeprefix("r#") for word in self.words)
        self.plain_word_set: frozenset[str] = frozenset(self.plain_words)
        self.name_indexes: dict[str, list[int]] = {}
        for index, token in enumerate(self.tokenized.tokens):
            if token.kind == "identifier":
                self.name_indexes.setdefault(token.value, []).append(index)
        self.ends: dict[int, int] = style_footprint.delimiter_ends(self.words)
        self.parents: dict[int, int] = {}
        stack: list[int] = []
        for index in range(len(self.words)):
            if stack and self.ends[stack[-1]] == index:
                _ = stack.pop()
            if stack:
                self.parents[index] = stack[-1]
            if index in self.ends:
                stack.append(index)
        self.macros: tuple[tuple[int, int], ...] = style_footprint.macro_spans(self.words, self.ends)
        self.named_items: tuple[tuple[int, int], ...] = tuple(
            (index, self.ends.get(end, end) + 1)
            for index in sorted(style_footprint.code_item_starts(self.words))
            if index < len(self.words) and self.words[index] in ITEM_KEYWORDS
            for end in (self.stop(index + 1, self.block_end(index), frozenset({"{", ";"})),))
        self.macro_origins_uncertain: bool = self._uncertain_macro_origins()
        self.sites: tuple[PatternSite, ...] = self._pattern_sites()
        self.formats: frozenset[int] = self._format_arguments()
        self.spans: tuple[style_footprint.TokenSpan, ...] = style_footprint.token_spans(source)
        self.comments: tuple[_SourceComment, ...] = _source_comments(source, self.spans)

    def level(self, start: int, end: int, angles: bool = False) -> tuple[int, ...]:
        """Token indexes at one delimiter level; parameter lists also skip generic arguments."""
        result: list[int] = []
        cursor, depth = start, 0
        while cursor < end:
            word = self.words[cursor]
            if angles:
                depth = max(0, depth + (word == "<") - (word == ">") - 2 * (word == ">>"))
            if depth == 0:
                result.append(cursor)
            cursor = self.ends.get(cursor, cursor) + 1
        return tuple(result)

    def stop(self, start: int, end: int, marks: frozenset[str]) -> int:
        return next((index for index in self.level(start, end) if self.words[index] in marks), end)

    def block_end(self, index: int) -> int:
        parent = self.parents.get(index, -1)
        while parent >= 0 and self.words[parent] != "{":
            parent = self.parents.get(parent, -1)
        return self.ends.get(parent, len(self.words))

    def _parameters(self, start: int, end: int, kind: str, body: tuple[int, int]) -> list[PatternSite]:
        sites: list[PatternSite] = []
        begin = start
        for finish in (*[i for i in self.level(start, end, True) if self.words[i] == ","], end):
            colon = next((i for i in self.level(begin, finish) if self.words[i] == ":"), finish)
            if begin < colon and "self" not in self.words[begin:colon]:
                sites.append(PatternSite(kind, begin, colon, ((begin, colon), body)))
            begin = finish + 1
        return sites

    def wrapped_parameter_comma(self, index: int) -> bool:
        """Identify a comma before the closing parenthesis of a wrapped function signature."""
        if self.words[index:index + 2] != (",", ")") or self.tokenized.lines[index] == self.tokenized.lines[index + 1]:
            return False
        opening = self.parents.get(index)
        return opening is not None and self.ends[opening] == index + 1 and any(
            site.kind == "fn parameter" and self.parents.get(site.start) == opening for site in self.sites)

    def _pattern_sites(self) -> tuple[PatternSite, ...]:
        sites: list[PatternSite] = []
        words, size = self.words, len(self.words)
        closure_ends: set[int] = set()
        for index, word in enumerate(words):
            if _contains(self.macros, index):
                continue
            lead = words[index - 1] if index else ""
            end = self.block_end(index)
            if word == "let" and lead in {"{", "}", ";", "]", "if", "while", "&&"}:
                finish = self.stop(index + 1, end, frozenset({"=", ";", ":", "else"}))
                if finish == end:
                    continue
                pattern_end = finish
                if words[finish] == ":":
                    finish = self.stop(finish + 1, end, frozenset({"=", ";"}))
                if lead in {"if", "while", "&&"}:
                    body = self.stop(finish + 1, end, frozenset({"&&", "{", "=>", ";"}))
                    # An unparenthesized block expression can be mistaken for the condition's body.
                    if body == finish + 1 or any(words[i] in {"if", "match", "loop", "while", "for", "async", "unsafe", "|"}
                                                 for i in self.level(finish + 1, body)):
                        continue
                    if body < end and words[body] in {"&&", "{"}:
                        block = self.stop(body, end, frozenset({"{", "=>", ";"}))
                        if block in self.ends and words[block] == "{":
                            sites.append(PatternSite("condition let", index + 1, pattern_end,
                                                     ((index + 1, pattern_end), (body, self.ends[block] + 1))))
                else:
                    semi = self.stop(finish, end, frozenset({";"}))
                    if semi < end:
                        sites.append(PatternSite("let", index + 1, pattern_end,
                                                 ((index + 1, pattern_end), (semi + 1, end))))
            elif word == "fn" and index + 2 < size and style_footprint.IDENTIFIER.fullmatch(words[index + 1]):
                paren = next((i for i in self.level(index + 2, end, True) if words[i] in {"(", "{", ";"}), end)
                if paren not in self.ends or words[paren] != "(":
                    continue
                close = self.ends[paren]
                body = self.stop(close + 1, end, frozenset({"{", ";"}))
                if body in self.ends and words[body] == "{":
                    sites.extend(self._parameters(paren + 1, close, "fn parameter", (body, self.ends[body] + 1)))
            elif word == "|" and index not in closure_ends and lead in {
                    "(", "[", "{", ",", ";", "=", "=>", "move", "return", "&&", "||", "!", ":", "async", "else"}:
                close = self.stop(index + 1, end, frozenset({"|", ";", "=>"}))
                if close == end or words[close] != "|":
                    continue
                closure_ends.add(close)
                body = close + 1
                if words[body:body + 1] == ("->",):
                    body = self.stop(body + 1, end, frozenset({"{", ";", "=>"}))
                if body >= end:
                    continue
                end = min(end, self.ends.get(self.parents.get(index, -1), end))
                finish = (self.ends[body] + 1 if words[body] == "{" and body in self.ends
                          else self.stop(body, end, frozenset({",", ";", "=>"})))
                if finish < size and words[finish] == "=>":
                    continue
                sites.extend(self._parameters(index + 1, close, "closure", (body, finish)))
            elif word == "for" and lead in {
                    "{", "}", ";", "=", "=>", "(", ",", ":", "else", "]", "return", "break"}:
                if words[index + 1:index + 2] == ("<",):
                    continue
                finish = self.stop(index + 1, end, frozenset({"in", ";", "{"}))
                if finish == end or words[finish] != "in":
                    continue
                body = self.stop(finish + 1, end, frozenset({"{", ";", "=>"}))
                if body in self.ends and words[body] == "{":
                    sites.append(PatternSite("for", index + 1, finish,
                                             ((index + 1, finish), (body, self.ends[body] + 1))))
            elif word == "match":
                body = self.stop(index + 1, end, frozenset({"{", ";"}))
                if body not in self.ends or words[body] != "{":
                    continue
                finish, begin = self.ends[body], body + 1
                while begin < finish:
                    arrow = self.stop(begin, finish, frozenset({"=>", ","}))
                    if arrow == finish or words[arrow] != "=>":
                        break
                    guard = self.stop(begin, arrow, frozenset({"if"}))
                    arm = arrow + 1
                    arm_end = (self.ends[arm] + 1 if arm in self.ends and words[arm] == "{"
                               else self.stop(arm, finish, frozenset({","})))
                    sites.append(PatternSite("match arm", begin, guard, ((begin, arm_end),)))
                    begin = arm_end + int(words[arm_end:arm_end + 1] == (",",))
        return tuple(sites)

    def binding_word(self, site: PatternSite, index: int, name: str, *, raw: bool = False) -> bool:
        words = self.words
        actual = words[index].removeprefix("r#") if raw else words[index]
        expected = name.removeprefix("r#") if raw else name
        if (not site.start <= index < site.end or actual != expected or name in style_footprint.RUST_KEYWORDS
                or not raw and name.startswith("r#") or not style_footprint.IDENTIFIER.fullmatch(name)):
            return False
        previous = words[index - 1] if index else ""
        following = words[index + 1] if index + 1 < len(words) else ""
        if previous in {".", "::", "'"} or following in {"::", "(", "{", "!"}:
            return False
        return following != ":" or self.parents.get(index) == self.parents.get(site.start)

    def locate(self, rename: BindingRename) -> BindingScope | NoBindingScope:
        lines = [i for i, text in enumerate(self.source.splitlines(), 1) if text.strip() == rename.text.strip()]
        if not lines:
            return NoBindingScope("finding text is absent")
        distance = min(abs(line - rename.line) for line in lines)
        nearest = [line for line in lines if abs(line - rename.line) == distance]
        if len(nearest) != 1:
            return NoBindingScope("finding location is tied")
        candidates = [(index, site) for site in self.sites for index in range(site.start, site.end)
                      if self.tokenized.lines[index] == nearest[0] and self.binding_word(site, index, rename.old)]
        if len({index for index, _ in candidates}) != 1:
            return NoBindingScope("finding line does not hold exactly one binding")
        declaration, _ = min(candidates, key=lambda found: found[1].end - found[1].start)
        return self.scope_at(declaration)

    def scope_at(self, declaration: int) -> BindingScope | NoBindingScope:
        """Keep the exact declaration token through the existing visibility proof."""
        name = self.words[declaration]
        candidates = [site for site in self.sites if self.binding_word(site, declaration, name, raw=True)]
        if not candidates:
            return NoBindingScope("declaration token has no binding scope")
        site = min(candidates, key=lambda found: found.end - found.start)
        if site.kind in {"condition let", "let"}:
            end = self.block_end(site.start)
            scrutinee = self.stop(site.end, end, frozenset({"="})) + 1
            if site.kind == "condition let":
                # The existing generic-aware delimiter walk is only a refusal boundary:
                # any brace it skips disqualifies the scrutinee, including const arguments.
                finish = next((i for i in self.level(scrutinee, end, True)
                               if self.words[i] in {"&&", "{", ";", "=>"}), end)
            else:
                finish = self.stop(scrutinee, end, frozenset({"else", ";"}))
                if self.words[finish:finish + 1] != ("else",):
                    finish = scrutinee
            if "{" in self.words[scrutinee:finish]:
                return NoBindingScope("condition let scrutinee contains a block")
        if site.kind == "for":
            iterator = site.end + 1
            body, finish = site.ranges[-1]
            following = self.words[finish:finish + 1]
            if (body == iterator or "{" in self.words[iterator:body]
                    or set(self.words[iterator:body]) & {"if", "match", "loop", "while", "for", "async", "unsafe"}
                    or following and following[0] in {"else", "{", ".", "?", "(", "[", "+", "-", "*", "/", "|", "&"}):
                return NoBindingScope("for iterator contains a block before its body")
        hidden = [(begin, finish) for other in self.sites if other != site
                  and _contains(site.ranges, other.start)
                  and any(self.binding_word(other, index, name, raw=True) for index in range(other.start, other.end))
                  for begin, finish in other.ranges]
        # Named items cannot capture their surrounding local bindings.
        hidden.extend((start, end) for start, end in self.named_items if _contains(site.ranges, start))
        ranges = list(site.ranges)
        for begin, finish in hidden:
            ranges = [(a, b) for start, end in ranges for a, b in
                      ((start, min(end, begin)), (max(start, finish), end)) if a < b]
        return BindingScope(site.kind, declaration, tuple(ranges))

    def _other_function_locals(self, rename: BindingRename, occurrences: list[int]) -> bool:
        """Prove that each occurrence belongs to a local in a different function."""
        target = self.locate(rename)
        if isinstance(target, NoBindingScope) or self._item_or_type(rename.new):
            return False
        reading = finding_sites.SourceSites(self.source).item_reading
        if isinstance(reading, finding_sites.UnreadableSourceItems):
            return False
        locals_by_function: dict[int, list[BindingScope]] = {}
        for index in occurrences:
            if _contains(target.ranges, index) or _contains(self.macros, index):
                return False
            owner = max((item for item in reading if item.token_start <= index < item.token_end),
                        key=lambda item: item.token_start, default=None)
            if (owner is None or owner.kind != "fn" or owner.token_start <= target.declaration < owner.token_end
                    or isinstance(owner.body_reading, finding_sites.UnreadItemBody)):
                return False
            bindings = locals_by_function.setdefault(owner.token_start, [])
            local = self.scope_at(index)
            if isinstance(local, BindingScope):
                bindings.append(local)
            elif (not self.name_word(index) or self.shorthand(index)
                  or any(site.start <= index < site.end for site in self.sites)
                  or not any(_contains(binding.ranges, index) for binding in bindings)):
                return False
        return True

    def file_refusal(self, rename: BindingRename, *, resolve_names: bool = False) -> str:
        """Whole-file exclusions: local visibility cannot prove these names are safe to rename."""
        occurrences = self.name_indexes.get(rename.new)
        if not resolve_names and (self.name_indexes.get("r#" + rename.new)
                                  or occurrences and not self._other_function_locals(rename, occurrences)):
            return "new name already occurs in file"
        if style_footprint.holds_glob_use(self.words):
            return "file contains a glob import"
        if resolve_names:
            return ""
        return "old name also occurs as an item or type" if self._item_or_type(rename.old) else ""

    def _item_or_type(self, name: str) -> bool:
        binding_indexes = {i for site in self.sites for i in range(site.start, site.end)
                           if self.binding_word(site, i, name)}
        names = {name, "r#" + name}
        if any(self.words[i] in names for start, end in style_footprint.attribute_spans(self.words)
               for i in range(start, end)) or any(
                   self.words[i] in names and (self.words[i - 1:i] == ("::",) or self.words[i + 1:i + 2] == ("::",))
                   for i in range(len(self.words))):
            return True
        # Item headers include generic declarations, aliases, imports and all signature types.
        # Exempt only identified parameter patterns; a matching name elsewhere in a header refuses the file.
        for i, word in enumerate(self.words):
            if word in {"fn", "struct", "union", "enum", "trait", "type", "const", "static", "mod", "use", "impl"}:
                end = self.stop(i + 1, len(self.words), frozenset({";"} if word == "use" else {"{", ";"}))
                if word in {"enum", "trait"} and end in self.ends:
                    end = self.ends[end] + 1
                if any(self.words[j] in names and j not in binding_indexes
                       for j in range(i + 1, end)):
                    return True
            # A literal field has a value after the colon. A declared field has a type.
            if word == ":" and i >= 2 and self.words[i - 2] in {"{", ","}:
                parent = self.parents.get(i)
                if parent is not None and self.words[parent] == "{" and not any(
                        self.words[start] in {"struct", "union", "enum"} and start < parent < end
                        for start, end in self.named_items):
                    continue
            # Check type annotations, casts and explicit generic arguments.
            if word in {":", "->", "as"} or word == "<" and i and self.words[i - 1] == "::":
                end = next((j for j in self.level(i + 1, len(self.words), True)
                            if self.words[j] in {"=", ";", ",", "{", "}", ")", "=>", "|", ">", ">>"}), len(self.words))
                if any(self.words[j] in names and j not in binding_indexes
                       for j in range(i + 1, end)):
                    return True
        return False

    def _uncertain_macro_origins(self) -> bool:
        """Definitions and possible imports invalidate every standard macro name in this file."""
        if self.plain_word_set & {"macro_rules", "macro_use", "macro"} or style_footprint.holds_glob_use(self.words):
            return True
        called = {word for i, word in enumerate(self.plain_words[:-1]) if self.plain_words[i + 1] == "!"}
        return any(self.plain_words[i] in called for i in style_footprint.use_words(self.words, self.ends))

    def uncertain_format_macros(self) -> bool:
        """A format-looking macro has no established capture semantics in these files."""
        names = {"println", "eprintln", "print", "eprint", "format", "format_args", "panic", "unreachable", "todo",
                 "unimplemented", "write", "writeln", "assert", "debug_assert", "assert_eq", "assert_ne",
                 "debug_assert_eq", "debug_assert_ne"}
        if "macro_rules" in self.plain_word_set:
            return True
        for i, word in enumerate(self.words):
            if word == "use":
                end = self.stop(i + 1, len(self.words), frozenset({";"}))
                if names & set(self.words[i + 1:end]):
                    return True
        return any(self.words[bang - 2:bang - 1] == ("::",) and self.words[bang - 1] in names
                   for bang, _ in self.macros)

    def binding_comments(self, scope: BindingScope, rename: BindingRename, *,
                         current: tuple[_SourceComment, ...] = ()) -> BindingComments | NoBindingScope:
        indexes = {i for i, comment in enumerate(self.comments)
                   if any(start <= comment.gap < end or comment.gap == end and self.words[end - 1] != "}"
                          for start, end in scope.ranges)}
        functions: list[str] = []
        if scope.kind == "fn parameter":
            for fn, word in enumerate(self.words[:scope.declaration]):
                if word != "fn":
                    continue
                paren = next((i for i in self.level(fn + 2, len(self.words), True)
                              if self.words[i] in {"(", "{", ";"}), len(self.words))
                if not paren < scope.declaration < self.ends.get(paren, paren):
                    continue
                functions.append(self.words[fn + 1])
                prefix = min((start for start, owner in style_footprint.attribute_owners(self.words).items()
                              if owner == fn), default=fn)
                openings = {end: start for start, end in self.ends.items()}
                while prefix:
                    previous = prefix - 1
                    if self.words[previous] in {"pub", "async", "unsafe", "const", "extern"}:
                        prefix = previous
                    elif previous in openings and self.words[previous] == ")" and openings[previous] > 0 and self.words[openings[previous] - 1] == "pub":
                        prefix = openings[previous] - 1
                    elif self.tokenized.tokens[previous].kind == "literal" and previous and self.words[previous - 1] == "extern":
                        prefix = previous - 1
                    else:
                        break
                indexes.update(i for i, comment in enumerate(self.comments)
                               if prefix <= comment.gap <= fn and style_footprint.outer_doc(comment.text))
                break
        edits: list[CommentRename] = []
        for i in sorted(indexes):
            comment = self.comments[i]
            code = set(backtick_mentions(comment.text, rename.old))
            for start, end in identifier_mentions(comment.text, rename.old):
                link = (comment.text[start - 1:start] == "[" and comment.text[end:end + 1] == "]"
                        or comment.text[max(0, start - 2):start] == "](" and comment.text[end:end + 1] == ")")
                if (start, end) not in code and not link:
                    if i < len(current) and comment.text == current[i].text:
                        continue
                    return NoBindingScope("prose names the binding")
                edits.append(CommentRename(comment.start + start, comment.start + end, rename.new))
        return BindingComments(tuple(edits), frozenset(indexes), tuple(functions))

    def shorthand(self, index: int) -> bool:
        parent = self.parents.get(index, -1)
        body = any(site.kind in {"closure", "fn parameter"} and site.ranges[-1][0] == parent for site in self.sites)
        return (parent >= 0 and self.words[parent] == "{" and not body
                and style_footprint.shorthand_field(self.words, index))

    def name_word(self, index: int) -> bool:
        words = self.words
        if not style_footprint.IDENTIFIER.fullmatch(words[index]):
            return False
        previous = words[index - 1] if index else ""
        following = words[index + 1] if index + 1 < len(words) else ""
        if previous in {".", "::", "'"} or following in {"::", "!"}:
            return False
        parent = self.parents.get(index, -1)
        field = (following == ":" and previous in {"{", ","} and parent >= 0 and words[parent] == "{"
                 and not any(self.binding_word(site, index, words[index]) for site in self.sites
                             if site.kind in {"closure", "fn parameter"}))
        return not field

    def parameter_collision(self, scope: BindingScope, name: str) -> bool:
        """Sibling parameters share a body even when an inner shadow has split the located scope's ranges."""
        if scope.kind not in {"fn parameter", "closure"}:
            return False
        bodies = {site.ranges[-1] for site in self.sites if site.kind == scope.kind
                  and site.start <= scope.declaration < site.end}
        return any(site.ranges[-1] in bodies and any(self.binding_word(site, i, name) for i in range(site.start, site.end))
                   for site in self.sites if site.kind == scope.kind)

    def declaration(self, rename: BindingRename) -> RenameDeclaration | NoBindingScope:
        lines = [i for i, text in enumerate(self.source.splitlines(), 1) if text.strip() == rename.text.strip()]
        if not lines:
            return NoBindingScope("finding text is absent")
        distance = min(abs(line - rename.line) for line in lines)
        nearest = [line for line in lines if abs(line - rename.line) == distance]
        if len(nearest) != 1:
            return NoBindingScope("finding location is tied")
        return self.declaration_on_line(rename, nearest[0])

    def declaration_on_line(self, rename: BindingRename, line: int) -> RenameDeclaration | NoBindingScope:
        """Classify the coordinate with the same declaration reader, independently of line bytes."""
        indexes = {i for i, span in enumerate(self.spans) if self.tokenized.lines[i] == line
                   and span.token.value.removeprefix("r#") == rename.old.removeprefix("r#")}
        candidates: dict[int, BindingScope] = {}
        for site in self.sites:
            for i in indexes:
                if self.binding_word(site, i, rename.old, raw=True):
                    candidates[i] = BindingScope(site.kind, i, site.ranges)
        # A preceding keyword is not an item proof: e.g. `const g` can be
        # a generic parameter. Reuse the closed item reader's statement/item
        # positions, including its delimiter and attribute/visibility grammar.
        reading = finding_sites.SourceSites(self.source).item_reading
        items = () if isinstance(reading, finding_sites.UnreadableSourceItems) else reading
        attributes = dict(style_footprint.attribute_spans(self.words))
        for item in items:
            start = item.token_start
            while start in attributes:
                start = attributes[start]
            header = item.header_reading
            if isinstance(header, finding_sites.UnreadItemHeader):
                continue
            keyword = header.keyword
            word = self.words[keyword]
            name = keyword + (2 if word == "macro_rules" or self.words[keyword:keyword + 2] == ("static", "mut") else 1)
            if word in ITEM_KEYWORDS | {"macro_rules"} and name in indexes and name not in candidates:
                candidates[name] = BindingScope("item", name, ((item.token_start, item.token_end),))
            if word not in {"struct", "enum", "union"}:
                continue
            body_reading = item.body_reading
            if isinstance(body_reading, finding_sites.UnreadItemBody):
                continue
            body = body_reading.tokens.start
            if body not in self.ends or self.words[body] != "{":
                continue
            # A field exemption needs a direct field position. Descendants of
            # its type/initializer delimiters are expressions, never fields.
            fields: frozenset[int] = field_sites(self.words, body, self.ends[body]) if word != "enum" else frozenset()
            variants: set[int] = set()
            if word == "enum":
                for enum in style_footprint.enum_bodies(self.words):
                    if enum.start != body:
                        continue
                    variants.update(enum.variants)
                    for variant in enum.variants:
                        opening = variant + 1
                        if self.words[opening:opening + 1] == ("{",) and opening in self.ends:
                            fields |= field_sites(self.words, opening, self.ends[opening])
            for i in indexes:
                if i not in candidates and (i in fields or i in variants):
                    candidates[i] = BindingScope("field" if i in fields else "variant", i,
                                                 ((start, self.ends[body] + 1),))
        if len(candidates) != 1:
            return NoBindingScope("finding line has no unique declaration of " + repr(rename.old))
        index, scope = next(iter(candidates.items()))
        # Reuse precise shadowing ranges where available, without any file-wide refusal.
        if scope.kind not in {"field", "variant", "item"}:
            local = self.scope_at(index)
            if isinstance(local, NoBindingScope):
                return NoBindingScope(local.reason)
            scope = local
        return RenameDeclaration(self.spans[index].start, scope)

    def outer_binding(self, scope: BindingScope, name: str) -> OuterBindingBlocked | OuterBindingUnproved | NoOuterBindingBlock:
        """Item-local absence policy; the pattern reader supplies binding diagnostics only."""
        if scope.kind in {"field", "variant", "item"}:
            return NoOuterBindingBlock()
        target = scope.declaration
        reading = finding_sites.SourceSites(self.source).item_reading
        if isinstance(reading, finding_sites.UnreadableSourceItems):
            return OuterBindingUnproved("containing item unread: " + str(reading), self.tokenized.lines[target], self.source.splitlines()[self.tokenized.lines[target] - 1])
        enclosing = tuple(item for item in reading if item.token_start <= target < item.token_end)
        if not enclosing:
            return OuterBindingUnproved("target has no established containing item", self.tokenized.lines[target], self.source.splitlines()[self.tokenized.lines[target] - 1])
        if any(sum(other.identity == owner.identity for other in reading) != 1 for owner in enclosing):
            return OuterBindingUnproved("recorded item path is not unique in current source", self.tokenized.lines[target], self.source.splitlines()[self.tokenized.lines[target] - 1])
        return self.item_presence(enclosing, target, name)

    def item_presence(self, enclosing: tuple[finding_sites.EnclosingItem, ...], target: int,
                      name: str) -> OuterBindingBlocked | OuterBindingUnproved | NoOuterBindingBlock:
        """Read the current item for refusal evidence without granting local admission."""
        item = max(enclosing, key=lambda owner: owner.token_start)
        region = set(range(item.token_start, item.token_end))
        for owner in enclosing:
            if owner.kind in {"impl", "trait"}:
                header = owner.header_reading
                if isinstance(header, finding_sites.UnreadItemHeader):
                    return OuterBindingUnproved("containing item header unread", self.tokenized.lines[target])
                region.update(range(owner.token_start, header.end))
        # Attributes belong to every enclosing item, including the containing module.
        attributes = style_footprint.attribute_owners(self.words)
        try:
            policy: dict[str, object] = tomllib.loads(Path(__file__).with_name("rename_policy.toml").read_text())
            inert = policy.get("inert_attributes")
            standard = policy.get("std_macros")
            if not isinstance(inert, list) or not all(isinstance(word, str) for word in cast(list[object], inert)):
                raise ValueError("inert_attributes must be a list of names")
            if not isinstance(standard, list) or not all(isinstance(word, str) for word in cast(list[object], standard)):
                raise ValueError("std_macros must be a list of names")
        except (OSError, ValueError) as error:
            return OuterBindingUnproved("rename presence policy unread: " + str(error))
        enclosing_braces = {opening for opening, closing in self.ends.items()
                            if self.words[opening] == "{" and opening < target < closing}
        for start, finish in style_footprint.attribute_spans(self.words):
            owner = attributes.get(start, -1)
            inner = self.words[start + 1:start + 2] == ("!",)
            # Inner attributes belong to their brace scope, not the following item.
            # One brace ancestry applies equally to items and statement scopes.
            parent = self.parents.get(start, -1)
            inherited_inner = inner and (parent == -1 or parent in enclosing_braces)
            if not (inherited_inner or start in region or any(
                    item.token_start <= start <= owner < item.header_reading.end
                    for item in enclosing if isinstance(item.header_reading, finding_sites.ReadItemHeader))):
                continue
            at = start + (3 if self.words[start + 1:start + 2] == ("!",) else 2)
            name_at = self.plain_words[at] if at < finish else "<unread>"
            if name_at not in inert or self.words[at + 1:at + 2] == ("::",):
                line = self.tokenized.lines[start]
                return OuterBindingUnproved(f"unresolved attribute macro {name_at!r} at line {line}",
                                            line, self.source.splitlines()[line - 1])
        for bang, finish in self.macros:
            if bang in region:
                macro = self.plain_words[bang - 1]
                start = bang - 1
                while start >= 2 and self.words[start - 1] == "::":
                    start -= 2
                prefixes = frozenset[tuple[str, ...]]() if self.macro_origins_uncertain else style_footprint.STANDARD_PATH_PREFIXES
                unresolved = style_footprint.macro_refusal(self.plain_words[start:finish], frozenset({macro}), prefixes)
                if macro not in standard or unresolved:
                    line = self.tokenized.lines[bang]
                    return OuterBindingUnproved(f"unresolved bang macro {macro!r} at line {line}",
                                                line, self.source.splitlines()[line - 1])
        wanted = name.removeprefix("r#")
        occurrences = tuple(index for index in sorted(region)
                            if self.tokenized.tokens[index].kind == "identifier" and self.plain_words[index] == wanted)
        for index in occurrences:
            for site in self.sites:
                if not _contains(site.ranges, target) or not self.binding_word(site, index, wanted, raw=True):
                    continue
                outer = self.scope_at(index)
                if isinstance(outer, BindingScope) and _contains(outer.ranges, target):
                    line = self.tokenized.lines[index]
                    return OuterBindingBlocked(f"rename blocked by outer binding {wanted!r} at line {line}",
                                               wanted, line, self.source.splitlines()[line - 1])
        if occurrences:
            line = self.tokenized.lines[occurrences[0]]
            return OuterBindingUnproved(f"wanted name already used in this item: {wanted!r} at line {line}",
                                        line, self.source.splitlines()[line - 1])
        if any(isinstance(owner.body_reading, finding_sites.UnreadItemBody) for owner in enclosing):
            return OuterBindingUnproved("containing item body unread", self.tokenized.lines[target],
                                        self.source.splitlines()[self.tokenized.lines[target] - 1])
        return NoOuterBindingBlock()

    def unread_binding(self, scope: BindingScope, rename: BindingRename) -> bool:
        """Refuse scoping syntax the scan cannot account for, including bindings inside macro token trees."""
        parsed = {site.start - 1 for site in self.sites}
        if any(_contains(scope.ranges, i) and word == "let" and i not in parsed for i, word in enumerate(self.words)):
            return True
        for bang, finish in self.macros:
            if not any(start < finish and bang < end for start, end in scope.ranges):
                continue
            if set(self.words[bang:finish]) & {"let", "fn", "for", "|"}:
                return True
            if self.words[bang - 1] == "matches":
                comma = self.stop(bang + 2, finish - 1, frozenset({","}))
                guard = self.stop(comma + 1, finish - 1, frozenset({"if"}))
                if {rename.old, rename.new} & set(self.words[comma + 1:guard]):
                    return True
        return False

    def _format_arguments(self) -> frozenset[int]:
        result: set[int] = set()
        plain = {"println", "eprintln", "print", "eprint", "format", "format_args", "panic", "unreachable",
                 "todo", "unimplemented"}
        for bang, finish in self.macros:
            name = self.words[bang - 1] if bang else ""
            minimum = (0 if name in plain else 1 if name in {"write", "writeln", "assert", "debug_assert"}
                       else 2 if name in {"assert_eq", "assert_ne", "debug_assert_eq", "debug_assert_ne"} else -1)
            if minimum < 0:
                continue
            argument = 0
            for index in self.level(bang + 2, finish - 1):
                if self.words[index] == ",":
                    argument += 1
                elif argument == minimum and (self.words[index].startswith('"') or re.match(r'r#*"', self.words[index])):
                    # Only a literal at the start of the format argument has Rust capture semantics.
                    previous = self.words[index - 1]
                    if previous in {"(", "[", "{", ","}:
                        result.add(index)
        return frozenset(result)


class BindingScopeReader:
    """Binding locations and refusals sharing one immutable source scan."""

    def __init__(self, source: str) -> None:
        self._scan: _BindingScan | NoBindingScope
        try:
            self._scan = _BindingScan(source)
        except style_footprint.UnreadableTokenSpans as error:
            self._scan = NoBindingScope(str(error))

    def scope(self, rename: BindingRename) -> BindingScope | NoBindingScope:
        if isinstance(self._scan, NoBindingScope):
            return self._scan
        refusal = self._scan.file_refusal(rename)
        return NoBindingScope(refusal) if refusal else self._scan.locate(rename)


def binding_scope(source: str, rename: BindingRename) -> BindingScope | NoBindingScope:
    """Locate one binding and subtract each inner pattern and scope that shadows its old name."""
    return BindingScopeReader(source).scope(rename)


RESOLVABLE_NAME_REFUSALS = frozenset({"new name already occurs in file", "old name also occurs as an item or type"})


def resolution_scope(source: str, rename: BindingRename) -> BindingScope | NoBindingScope:
    """Locate a candidate for LSP proof; this is not evidence that its rename is safe.

    Only the two whole-file name exclusions yield to resolution. Ledger callers continue using binding_scope
    and binding_rename_check, whose text refusals are unchanged.
    """
    try:
        scan = _BindingScan(source)
    except style_footprint.UnreadableTokenSpans as error:
        return NoBindingScope(str(error))
    refusal = scan.file_refusal(rename, resolve_names=True)
    return NoBindingScope(refusal) if refusal else scan.locate(rename)


def binding_comments(source: str, rename: BindingRename) -> BindingComments | NoBindingScope:
    """Plan only exact code/link mentions; prose requires a normal ticket."""
    try:
        scan = _BindingScan(source)
    except style_footprint.UnreadableTokenSpans as error:
        return NoBindingScope(str(error))
    scope = scan.locate(rename)
    return scope if isinstance(scope, NoBindingScope) else scan.binding_comments(scope, rename)


def _captures(literal: str) -> tuple[tuple[int, int], ...]:
    """Named format captures, including width/precision uses so an unedited use cannot disappear from the proof."""
    captures: list[tuple[int, int]] = []
    cursor = 0
    while cursor < len(literal):
        if literal[cursor:cursor + 2] in {"{{", "}}"}:
            cursor += 2
            continue
        if literal[cursor] == "{":
            end = literal.find("}", cursor + 1)
            if end < 0:
                break
            name = style_footprint.IDENTIFIER.match(literal, cursor + 1)
            if name and name.end() <= end and literal[name.end():name.end() + 1] in {"}", ":"}:
                captures.append(name.span())
            for width in re.finditer(r"[A-Za-z_][A-Za-z_0-9]*\$", literal[cursor + 1:end]):
                captures.append((cursor + 1 + width.start(), cursor + width.end()))
            cursor = end + 1
        else:
            cursor += 1
    return tuple(captures)


@dataclass(frozen=True)
class _BindingEdit:
    """An aligned name replacement, with token locations on both sides and its syntactic form."""

    before: int
    after: int
    old: str
    new: str
    form: str


def _binding_alignment(before: _BindingScan, after: _BindingScan,
                       pairs: frozenset[tuple[str, str]]) -> tuple[bool, tuple[_BindingEdit, ...], dict[int, int]]:
    edits: list[_BindingEdit] = []
    aligned: dict[int, int] = {}
    old, new = before.words, after.words
    a, b = 0, 0
    while a < len(old) and b < len(new):
        if old[a] == ")" and after.wrapped_parameter_comma(b):
            b += 1
            continue
        if new[b] == ")" and before.wrapped_parameter_comma(a):
            a += 1
            continue
        aligned[a] = b
        if (b + 2 < len(new) and new[b:b + 2] == (old[a], ":") and (old[a], new[b + 2]) in pairs
                and before.shorthand(a)):
            edits.append(_BindingEdit(a, b + 2, old[a], new[b + 2], "shorthand"))
            a, b = a + 1, b + 3
        elif (a + 2 < len(old) and old[a:a + 2] == (new[b], ":") and (old[a + 2], new[b]) in pairs
              and after.shorthand(b)):
            aligned[a + 1], aligned[a + 2] = b, b
            edits.append(_BindingEdit(a + 2, b, old[a + 2], new[b], "shorthand"))
            a, b = a + 3, b + 1
        elif old[a] == new[b]:
            a, b = a + 1, b + 1
        elif (old[a], new[b]) in pairs:
            edits.append(_BindingEdit(a, b, old[a], new[b], "name"))
            a, b = a + 1, b + 1
        elif a in before.formats and b in after.formats:
            left, right = old[a], new[b]
            left_captures, right_captures = _captures(left), _captures(right)
            if len(left_captures) != len(right_captures):
                return False, tuple(edits), aligned
            rebuilt, cursor = "", 0
            for (start, end), (target, finish) in zip(left_captures, right_captures):
                x, y = left[start:end], right[target:finish]
                if x != y:
                    if (x, y) not in pairs or left[start - 1] != "{":
                        return False, tuple(edits), aligned
                    edits.append(_BindingEdit(a, b, x, y, "capture"))
                rebuilt += left[cursor:start] + y
                cursor = end
            if rebuilt + left[cursor:] != right:
                return False, tuple(edits), aligned
            a, b = a + 1, b + 1
        else:
            return False, tuple(edits), aligned
    return a == len(old) and b == len(new), tuple(edits), aligned


def _inline_module_declaration(scan: _BindingScan, rename: BindingRename) -> int | None:
    for index in scan.name_indexes.get(rename.old, ()):
        if (scan.tokenized.lines[index] == rename.line
                and scan.words[index - 1:index + 2] == ("mod", rename.old, "{")):
            declaration = scan.declaration_on_line(rename, rename.line)
            if (isinstance(declaration, RenameDeclaration) and declaration.scope.kind == "item"
                    and declaration.scope.declaration == index):
                return index
    return None


def _inline_module_result(path: str, words: tuple[str, ...], declaration: int,
                          rename: BindingRename) -> AppliedInlineModuleRename:
    modules = inline_modules(words, style_footprint.code_item_starts(words))
    parents = tuple(module.name for module in enclosing(modules, declaration))
    qualifier, parent = (parents[:-1], parents[-1]) if parents else ((), file_module(path))
    return AppliedInlineModuleRename(ApprovedRename(qualifier, parent, rename.old, rename.new), parents)


def _inline_module_check(path: str, before: _BindingScan, after: _BindingScan, rename: BindingRename,
                         declaration: int, edits: tuple[_BindingEdit, ...], aligned: Mapping[int, int]) -> AppliedCheck:
    current = aligned[declaration]
    if after.words[current] == rename.old:
        return RenameNotApplied(path)
    mentions = {edit.before for edit in edits
                if (edit.old, edit.new, edit.form) == (rename.old, rename.new, "name")}
    if (after.words[current - 1:current + 2] != ("mod", rename.new, "{")
            or "r#" + rename.old in before.name_indexes or rename.old in after.plain_word_set
            or before.plain_word_set & NAME_MACROS or after.plain_word_set & NAME_MACROS
            or set(before.name_indexes[rename.old]) != mentions):
        return NoAppliedCheck("rename")
    starts = style_footprint.code_item_starts(before.words)
    imports = style_footprint.use_trees(before.words, starts).prefixes
    for index in mentions - {declaration}:
        if (index not in imports and before.words[index - 1:index] != ("::",)
                and before.words[index + 1:index + 2] != ("::",)):
            return NoAppliedCheck("rename")
        if any(start < index < end for start, end in before.macros):
            return NoAppliedCheck("rename")
    return _inline_module_result(path, before.words, declaration, rename)


def _module_item_form(words: tuple[str, ...], scope: tuple[str, ...], name: str) -> str | None:
    starts = style_footprint.code_item_starts(words)
    modules = inline_modules(words, starts)
    matches = [index for index in starts if words[index:index + 2] == ("mod", name)
               and tuple(module.name for module in enclosing(modules, index)) == scope]
    if not matches:
        return None
    if len(matches) != 1:
        return ""
    index = matches[0]
    if "path" in style_footprint.decorated_items(words).get(index, ()):
        return ""
    return words[index + 2] if index + 2 < len(words) else ""


def _split_child_file(folder: PurePosixPath, read: FileReader) -> bytes | MissingFile:
    files = [source for path in (folder.with_suffix(".rs"), folder / "mod.rs")
             if isinstance(source := read(str(path)), bytes)]
    return files[0] if len(files) == 1 else MissingFile()


def split_inline_module_check(path: str, before: str, rename: BindingRename, read: FileReader) -> AppliedCheck:
    """Prove an inline module rename at the same module path after an approved split."""
    folder = PurePosixPath(path).with_suffix("")
    root = read(str(folder / "mod.rs"))
    if not isinstance(root, bytes):
        return NoAppliedCheck("rename")
    try:
        original = _BindingScan(before)
    except style_footprint.UnreadableTokenSpans:
        return NoAppliedCheck("rename")
    declaration = _inline_module_declaration(original, rename)
    if declaration is None:
        return NoAppliedCheck("rename")
    proof = _inline_module_result(path, original.words, declaration, rename)
    if _module_item_form(original.words, proof.parent_modules, rename.new) is not None:
        return NoAppliedCheck("rename")
    scope: tuple[str, ...] = ()
    words = style_footprint.plain_words(root.decode(errors="replace"))
    for name in proof.parent_modules:
        form = _module_item_form(words, scope, name)
        folder /= name
        if form == "{":
            scope += (name,)
        elif form == ";" and isinstance(child := _split_child_file(folder, read), bytes):
            words = style_footprint.plain_words(child.decode(errors="replace"))
            scope = ()
        else:
            return NoAppliedCheck("rename")
    form = _module_item_form(words, scope, rename.new)
    if form == "{" or (form == ";" and isinstance(_split_child_file(folder / rename.new, read), bytes)):
        return proof
    if _module_item_form(words, scope, rename.old) in {"{", ";"}:
        return RenameNotApplied(path)
    return NoAppliedCheck("rename")


def binding_rename_check(path: str, before: str, after: str, renames: tuple[BindingRename, ...]) -> BindingProof:
    """Prove each scoped rename and whether those proven renames explain every token edit in the file."""
    try:
        original, edited = _BindingScan(before), _BindingScan(after)
    except style_footprint.UnreadableTokenSpans as error:
        return BindingProof({rename: NoAppliedCheck("rename") for rename in renames},
                            {rename: str(error) for rename in renames}, False, {})
    alignment, edits, aligned = _binding_alignment(original, edited, frozenset((r.old, r.new) for r in renames))
    checks: dict[BindingRename, AppliedCheck] = {}
    refusals: dict[BindingRename, str] = {}
    explained: set[_BindingEdit] = set()
    comment_plans: dict[BindingRename, BindingComments] = {}
    for rename in renames:
        declaration = _inline_module_declaration(original, rename)
        if declaration is not None:
            checks[rename] = (_inline_module_check(path, original, edited, rename, declaration, edits, aligned)
                              if alignment else NoAppliedCheck("rename"))
            continue
        scope = original.locate(rename)
        reason = original.file_refusal(rename)
        if reason:
            pass
        elif isinstance(scope, NoBindingScope):
            reason = scope.reason
        elif not alignment:
            reason = "tokens do not align as approved renames"
        else:
            comments = original.binding_comments(scope, rename, current=edited.comments)
            own = tuple(edit for edit in edits if (edit.old, edit.new) == (rename.old, rename.new)
                        and _contains(scope.ranges, edit.before))
            if not own:
                checks[rename] = RenameNotApplied(path)
                continue
            if not any(edit.before == scope.declaration for edit in own):
                reason = "declaration was not renamed"
            elif isinstance(comments, NoBindingScope):
                reason = comments.reason
            elif original.unread_binding(scope, rename):
                reason = "scope contains a binding whose visibility cannot be checked"
            elif any(edit.form == "capture" for edit in own) and original.uncertain_format_macros():
                reason = "file defines or imports a possible format macro"
            elif original.macro_origins_uncertain and any(
                    any(start < finish and bang < end for start, end in scope.ranges)
                    for bang, finish in original.macros):
                reason = "scope contains a macro with an uncertain origin"
            elif any(_contains(scope.ranges, i) for name in ("r#" + rename.old, "r#" + rename.new)
                     for i in original.name_indexes.get(name, ())):
                reason = "scope contains a raw spelling of the name"
            elif original.parameter_collision(scope, rename.new):
                reason = "another parameter binds the new name"
            elif any(_contains(scope.ranges, i) and not original.words[i].startswith("r")
                     and re.search(r"\\(?:u\{|x[0-9a-fA-F]{2})", original.words[i]) for i in original.formats):
                reason = "encoded format text can hide captures"
            elif any(_contains(scope.ranges, i) and original.words[i][start:end] == rename.new
                     for i in original.formats for start, end in _captures(original.words[i])):
                reason = "new format capture already occurs in scope"
            elif any(any(start < finish and bang < end for start, end in scope.ranges)
                     and original.words[bang - 1] not in style_footprint.STD_EXPRESSION_MACROS - {"concat", "stringify"}
                     for bang, finish in original.macros):
                reason = "scope contains a macro whose names cannot be checked"
            elif any(edit.form == "name" and (not original.name_word(edit.before)
                                             or original.shorthand(edit.before) or not edited.name_word(edit.after)
                                             or edited.shorthand(edit.after)) for edit in own):
                reason = "edit changes a field or qualified name"
            else:
                visible = {aligned[i] for start, end in scope.ranges for i in range(start, end) if i in aligned}
                # Expansion inserts a value token; collapse maps its old value to the surviving shorthand token.
                visible.update(edit.after for edit in own)
                targets = {edit.after for edit in own if edit.form != "capture"}
                if any(i in visible and edited.name_word(i) for i in edited.name_indexes.get(rename.old, ())):
                    checks[rename] = RenameNotApplied(path)
                    refusals[rename] = "scope holds a missed use"
                    continue
                if any(i in visible and i not in targets and edited.name_word(i)
                       for i in edited.name_indexes.get(rename.new, ())):
                    reason = "scope holds an unexplained new name"
                elif any(edited.words[i][start:end] == rename.old for i in edited.formats & visible
                         for start, end in _captures(edited.words[i])):
                    reason = "scope holds a missed format capture"
                else:
                    checks[rename] = AppliedInCode()
                    assert isinstance(comments, BindingComments)
                    comment_plans[rename] = comments
                    explained.update(own)
                    continue
        refusals[rename] = reason
        checks[rename] = NoAppliedCheck("rename")
    comments_explained, bad_comments = _check_binding_comments(original, edited, aligned, tuple(comment_plans.values()))
    for rename, plan in comment_plans.items():
        if plan.indexes & bad_comments:
            checks[rename] = NoAppliedCheck("rename")
            refusals[rename] = "comment rename is missing or has an unexplained edit"
    line_map: dict[int, int] = {}
    if alignment:
        for old_index, new_index in aligned.items():
            _ = line_map.setdefault(original.tokenized.lines[old_index], edited.tokenized.lines[new_index])
    return BindingProof(checks, refusals, alignment and comments_explained and all(edit in explained for edit in edits), line_map)


def binding_admission_check(before: str, renames: tuple[BindingRename, ...], proof: BindingProof, *,
                            current: str) -> BindingProof:
    """Compose local admission with edit proof; explicitly nonlocal companions confer no binding approval."""
    checks, refusals = dict(proof.checks), dict(proof.refusals)
    for rename in renames:
        admission = current_rename_admission(current, rename, before, companions=renames)
        if isinstance(admission, OuterBindingBlocked | OuterBindingUnproved):
            checks[rename] = admission
            refusals[rename] = admission.reason
    return BindingProof(checks, refusals, proof.explained and checks == proof.checks, proof.line_map)


def _check_binding_comments(before: _BindingScan, after: _BindingScan, aligned: Mapping[int, int],
                            plans: tuple[BindingComments, ...]) -> tuple[bool, frozenset[int]]:
    """Every comment stays at its aligned code boundary and changes only by planned mention replacements."""
    if len(before.spans) != len(before.words) or len(after.spans) != len(after.words):
        return False, frozenset(range(len(before.comments)))
    edits: dict[tuple[int, int], str] = {}
    for plan in plans:
        for edit in plan.edits:
            key = (edit.start, edit.end)
            if key in edits and edits[key] != edit.replacement:
                return False, frozenset(range(len(before.comments)))
            edits[key] = edit.replacement
    if len(before.comments) != len(after.comments):
        return False, frozenset(range(len(before.comments)))
    bad: set[int] = set()
    ordered_edits = sorted(edits.items(), reverse=True)
    for i, (original, edited) in enumerate(zip(before.comments, after.comments, strict=True)):
        expected = original.text
        for (start, end), replacement in ordered_edits:
            if original.start <= start < end <= original.end:
                expected = expected[:start - original.start] + replacement + expected[end - original.start:]
        gap = len(after.words) if original.gap == len(before.words) else aligned.get(original.gap, -1)
        if edited.text != expected or edited.gap != gap:
            bad.add(i)
    return not bad, frozenset(bad)


@dataclass(frozen=True)
class Declarations:
    """The word indexes that declare one name under its parent: fields, variants and impl, trait or module items."""

    sites: frozenset[int]


@dataclass(frozen=True)
class ScopedDeclarations:
    sites: frozenset[int]
    data_members: frozenset[int]


@dataclass(frozen=True)
class UncertainScan:
    """The scan does not read with certainty where the file declares the name under its parent.

    More than one item has the parent's name, its declaration carries an attribute other than a derive of std traits,
    the modules around its declaration do not end with the finding's path, or an impl names the parent in other
    modules, inside a block that is not a home module body, by a different path or in a header the scan does not read.
    """


@dataclass(frozen=True)
class InlineModule:
    """The name and the braces of one `mod` item whose body is in the file."""

    name: str
    start: int
    end: int


@dataclass(frozen=True)
class ImplBlock:
    """The braces of one impl that declares names under a parent."""

    start: int
    end: int


def approved_rename(kind: str, before: str, after: str) -> ApprovedRename | NoQualifiedRename:
    """The rename a finding approves, when its before and after are one `<parent>::<name>` pair."""
    old, new = before.split("::"), after.split("::")
    if (kind != "rename" or len(old) < 2 or len(old) != len(new)
            or old[:-1] != new[:-1] or old[-1] == new[-1]
            or not style_footprint.IDENTIFIER.fullmatch(old[-1])
            or not style_footprint.IDENTIFIER.fullmatch(new[-1])):
        return NoQualifiedRename()
    return ApprovedRename(tuple(old[:-2]), old[-2], old[-1], new[-1])


def file_rename(kind: str, path: str, after: str) -> FileRename | NoFileRename:
    """The file rename a finding approves, when its after starts with `Rename <a> to <b>` and its path ends with <a>."""
    match = FILE_RENAME.match(after)
    if kind != "rename" or not match or names_other_change(after[match.end():]):
        return NoFileRename()
    named_old, named_new = PurePosixPath(match[1]), PurePosixPath(match[2])
    stems = {named_old.stem, named_new.stem}
    if ((path != match[1] and not path.endswith("/" + match[1])) or named_old.parent != named_new.parent
            or len(stems) == 1 or stems & ROOT_STEMS or stems & style_footprint.RUST_KEYWORDS):
        return NoFileRename()
    return FileRename(path, path.removesuffix(match[1]) + match[2])


def classify_rename(path: str, before: str, after: str) -> FileRenamePlan | ItemRename | UnparsedFileRenames:
    """Classify complete file instructions and establish both sides of an item rename."""
    instruction = after.strip()
    first = FIRST_FILE_RENAME.match(instruction)
    if not first:
        if (FILE_INSTRUCTION_VERB.match(instruction) or RUST_FILE_SIDE.fullmatch(instruction)
                or RUST_FILE_SIDE.fullmatch(before.strip())):
            return UnparsedFileRenames()
        if RUST_ITEM_TARGET.fullmatch(instruction) and not RUST_ITEM_TARGET.fullmatch(before.strip()):
            return UnparsedFileRenames()
        qualified = approved_rename("rename", before, after)
        if isinstance(qualified, ApprovedRename):
            return ItemRename(qualified)
        binding = refactor_rename("rename", before, after, 0, "")
        if isinstance(binding, BindingRename) and (
            RUST_ITEM_TARGET.fullmatch(instruction)
            or re.search(r"[():={}\[\].]", before)
        ):
            return ItemRename(binding)
        return UnparsedFileRenames()
    pairs = [(first["old"], first["new"])]
    end = first.end()
    if description := RENAME_DESCRIPTION.match(instruction, end):
        end = description.end()
    while not END_OF_RENAME.fullmatch(instruction, end):
        if pair := NEXT_FILE_RENAME.match(instruction, end):
            pairs.append((pair["old"], pair["new"]))
            end = pair.end()
        elif update := REFERENCE_UPDATE.match(instruction, end):
            end = update.end()
        else:
            return UnparsedFileRenames()
    anchor = next((old for old, _ in pairs if path == old or path.endswith("/" + old)), "")
    if not anchor:
        return UnparsedFileRenames()
    prefix = path.removesuffix(anchor)
    folder = PurePosixPath(path).parent
    moves: list[FileRename] = []
    for source, destination in pairs:
        if source == anchor and PurePosixPath(source).parent == PurePosixPath(destination).parent:
            old, new = path, prefix + destination
        else:
            old = source if "/" in source else str(folder / source)
            new = destination if "/" in destination else str(PurePosixPath(old).with_name(destination))
        if source == anchor and old != path:
            return UnparsedFileRenames()
        old_path, new_path = PurePosixPath(old), PurePosixPath(new)
        stems = {old_path.stem, new_path.stem}
        if old_path.parent != new_path.parent or len(stems) != 2 or stems & (ROOT_STEMS | style_footprint.RUST_KEYWORDS):
            return UnparsedFileRenames()
        moves.append(FileRename(old, new))
    return FileRenamePlan(moves[0], tuple(moves[1:]))


def file_rename_sources(path: str, before: str, after: str) -> tuple[str, ...]:
    """Read the source paths of a file rename at its judged site."""
    if FIRST_FILE_RENAME.match(after.strip()):
        plan = classify_rename(path, before, after)
        if isinstance(plan, FileRenamePlan):
            return tuple(move.old for move in plan.moves)
    name = before.strip()
    if not RUST_FILE_SIDE.fullmatch(name):
        return ()
    name = name.strip("`")
    folder = PurePosixPath(path).parent
    return (path if path == name or path.endswith("/" + name) else str(folder / name),)


def reused_file_rename_paths(moves: Iterable[FileRename]) -> frozenset[str]:
    """Return paths that occur in more than one move."""
    seen: set[str] = set()
    reused: set[str] = set()
    for move in moves:
        for path in (move.old, move.new):
            if path in seen:
                reused.add(path)
            seen.add(path)
    return frozenset(reused)


def stated_file_renames(kind: str, path: str, after: str, *, before: str = "") -> tuple[FileRename, ...]:
    """Return the file moves that the finding permits."""
    if kind != "rename":
        return ()
    parsed = classify_rename(path, before, after)
    return parsed.moves if isinstance(parsed, FileRenamePlan) and not reused_file_rename_paths(parsed.moves) else ()


def _split_destination(folder: PurePosixPath, name: str) -> str:
    if "/" not in name:
        return str(folder / name)
    first = name.partition("/")[0]
    ancestors = (folder, *folder.parents)
    source_root = next((ancestor for ancestor in ancestors if ancestor.name == "src"), None)
    if source_root is not None and first in ("src", "tests", "benches", "examples"):
        return str(source_root.parent / name)
    for ancestor in ancestors:
        if ancestor.name == first:
            return str(ancestor.parent / name)
    return name if source_root is None else str(source_root / name)


def stated_split_destinations(kind: str, path: str, after: str) -> tuple[str, ...]:
    """Resolve destinations from the finding's folder, its crate folder, an ancestor folder or the crate source root."""
    if kind != "restructure":
        return ()
    folder = PurePosixPath(path).parent
    names = (match[1] for match in MOVE_DESTINATION.finditer(after))
    return tuple(dict.fromkeys(_split_destination(folder, name) for name in names))


def edits_module_owners(kind: str, path: str, after: str) -> bool:
    """Whether a finding changes the module of its Rust file, so it edits each file that declares that module: a
    restructure, or a rename of its own file in any words, also one that file_rename does not approve."""
    if kind == "restructure":
        return path.endswith(".rs")
    return kind == "rename" and any(path == match[1] or path.endswith("/" + match[1])
                                    for match in ANY_FILE_RENAME.finditer(after))


def names_other_change(rest: str) -> bool:
    """Whether the text after a file rename names a second file pair, or a move, split or merge it does not negate."""
    if SECOND_FILE_PAIR.search(rest):
        return True
    for move in CODE_MOVE.finditer(rest):
        clause = rest[max((start.end() for start in CLAUSE_START.finditer(rest, 0, move.start())), default=0):move.start()]
        negated_subject = NEGATED_SUBJECT.fullmatch(clause) and SUBJECT_MOVE_END.match(rest, move.end())
        negated_noun = NEGATED_NOUN.fullmatch(clause) and NOUN_MOVE_END.match(rest, move.end())
        negated_object = NEGATED_OBJECT.match(rest, move.end())
        if not (NEGATED_VERB.search(clause) or negated_subject or negated_noun or negated_object):
            return True
    return False


def file_module(path: str) -> str:
    """The parent name of the file's top level: `crate` for a crate root, else the module the file is."""
    file = PurePosixPath(path)
    if file.name in {"lib.rs", "main.rs"}:
        return "crate"
    return file.parent.name if file.name == "mod.rs" else file.stem


def body_start(words: tuple[str, ...], keyword: int) -> int:
    """The index of the `{` that opens the item at keyword, or the word count when the item has no braced body."""
    start = next((i for i in range(keyword + 2, len(words)) if words[i] in {"{", ";"}), len(words))
    return start if start < len(words) and words[start] == "{" else len(words)


def field_sites(words: tuple[str, ...], start: int, end: int) -> frozenset[int]:
    """The word indexes of the named fields in the struct body from start to end."""
    attributes = dict(style_footprint.attribute_spans(words))
    sites: set[int] = set()
    cursor = start + 1
    while cursor < end:
        while cursor in attributes:
            cursor = attributes[cursor]
        if cursor < end and words[cursor] == "pub":
            cursor += 1
            if cursor < end and words[cursor] == "(":
                cursor = style_footprint.closing(words, cursor) + 1
        if cursor + 1 < end and style_footprint.IDENTIFIER.fullmatch(words[cursor]) and words[cursor + 1] == ":":
            sites.add(cursor)
        while cursor < end and words[cursor] != ",":
            if words[cursor] in {"{", "(", "["}:
                cursor = style_footprint.closing(words, cursor)
            cursor += 1
        cursor += 1
    return frozenset(sites)


def inline_modules(words: tuple[str, ...], starts: frozenset[int]) -> tuple[InlineModule, ...]:
    """The `mod` items of the file that have a braced body, outer ones before the ones they hold."""
    modules: list[InlineModule] = []
    for index, word in enumerate(words[:-1]):
        if word == "mod" and index in starts and (start := body_start(words, index)) < len(words):
            modules.append(InlineModule(words[index + 1], start, style_footprint.closing(words, start)))
    return tuple(modules)


def enclosing(modules: tuple[InlineModule, ...], index: int) -> tuple[InlineModule, ...]:
    """The inline modules whose bodies hold the word at index, outermost first."""
    return tuple(module for module in modules if module.start < index < module.end)


def impl_blocks(words: tuple[str, ...], rename: ApprovedRename, trait: bool, starts: frozenset[int],
                modules: tuple[InlineModule, ...], home: tuple[InlineModule, ...]) -> tuple[ImplBlock, ...] | UncertainScan:
    """The braced impls whose names sit under the parent: the impls of the trait for a trait, else the inherent impls.

    The trait and the type of a header part at a `for` outside angle brackets that does not open a higher-ranked bound.
    Home is the inline modules around the parent's declaration; an impl that names the parent in other modules, inside
    a block that is not a home module body, or by a path the finding's path does not end with, gives an uncertain scan.
    """
    blocks: list[ImplBlock] = []
    qualifiers: set[tuple[str, ...]] = set()
    depth = 0
    for index, word in enumerate(words):
        depth += (word == "{") - (word == "}")
        if word != "impl" or index not in starts:
            continue
        start = next((i for i in range(index + 1, len(words)) if words[i] in {"{", ";"}), len(words))
        header = words[index + 1:start]
        if rename.parent not in header:
            continue
        depths: list[int] = []
        for part in header:
            depths.append((depths[-1] if depths else 0) + (part == "<") - (part == ">"))
        if min(depths) < 0 or depths[-1]:
            return UncertainScan()
        begin = depths.index(0) + 1 if header[0] == "<" else 0
        separators = tuple(i for i in range(begin, len(header))
                           if header[i] == "for" and not depths[i] and header[i + 1:i + 2] != ("<",))
        if len(separators) > 1:
            return UncertainScan()
        if bool(separators) != trait:
            continue
        path = type_path(header[begin:separators[0]] if separators else header[begin:])
        if not path:
            return UncertainScan()
        if path[-1] != rename.parent:
            continue
        qualifier = path[:-1]
        if (qualifier and rename.qualifier[-len(qualifier):] != qualifier or enclosing(modules, index) != home
                or depth != len(home)):
            return UncertainScan()
        qualifiers.add(qualifier)
        if start < len(words) and words[start] == "{":
            blocks.append(ImplBlock(start, style_footprint.closing(words, start)))
    return UncertainScan() if len(qualifiers) > 1 else tuple(blocks)


def std_derives_only(attributes: tuple[str, ...]) -> bool:
    """Whether every attribute in the words derives only std traits, so none of them adds a name."""
    return all(finish - start >= 6 and attributes[start + 2:start + 4] == ("derive", "(")
               and all(word in style_footprint.STD_DERIVES or word == "," for word in attributes[start + 4:finish - 2])
               for start, finish in style_footprint.attribute_spans(attributes))


def declaration_sites(words: tuple[str, ...], path: str, rename: ApprovedRename, name: str) -> Declarations | UncertainScan:
    """Where the file at path declares name directly under the rename's parent."""
    scope = _declaration_scope(words, path, rename)
    if isinstance(scope, UncertainScan):
        return scope
    return Declarations(frozenset(index for index in scope.sites if words[index] == name))


def _declaration_scope(words: tuple[str, ...], path: str, rename: ApprovedRename) -> ScopedDeclarations | UncertainScan:
    parent = rename.parent
    starts = style_footprint.item_starts(words)
    modules = inline_modules(words, starts)
    declared = tuple(index for index, word in enumerate(words[:-1])
                     if word in PARENT_KEYWORDS and index in starts and words[index + 1] == parent
                     and (word != "mod" or body_start(words, index) < len(words)))
    top_level = file_module(path) == parent
    attributes = style_footprint.decorated_items(words)
    if (len(declared) + int(top_level) > 1
            or not all(std_derives_only(attributes.get(index, ())) for index in declared)):
        return UncertainScan()
    home = enclosing(modules, declared[0]) if declared else ()
    home_path = tuple(module.name for module in home)
    qualifier = rename.qualifier[1:] if rename.qualifier[:1] == ("",) else rename.qualifier
    if (declared or top_level) and qualifier and home_path[-len(qualifier):] != qualifier:
        return UncertainScan()
    impls = impl_blocks(words, rename, any(words[index] == "trait" for index in declared), starts, modules, home)
    if isinstance(impls, UncertainScan):
        return UncertainScan()
    enum_starts = {body_start(words, index) for index in declared if words[index] == "enum"}
    enums = tuple(body for body in style_footprint.enum_bodies(words) if body.start in enum_starts)
    sites = {index for body in enums for index in body.variants}
    data_members = {index for body in enums if body.safe_attributes and not body.attributed_variants
                    for index in body.variants}
    bodies = [(block.start, block.end) for block in impls]
    if top_level:
        bodies.append((-1, len(words)))
    for index in declared:
        start = body_start(words, index)
        if start == len(words):
            continue
        if words[index] in {"struct", "union"}:
            fields = field_sites(words, start, style_footprint.closing(words, start))
            sites.update(fields)
            data_members.update(fields)
        elif words[index] in {"mod", "trait"}:
            bodies.append((start, style_footprint.closing(words, start)))
    for start, end in bodies:
        cursor = start + 1
        while cursor < end:
            if words[cursor] in ITEM_KEYWORDS and cursor in starts and cursor + 1 < end:
                sites.add(cursor + 1)
            if words[cursor] in {"{", "(", "["}:
                cursor = style_footprint.closing(words, cursor)
            cursor += 1
    return ScopedDeclarations(frozenset(sites), frozenset(data_members))


def file_move_applied(move: FileRename, read: FileReader) -> AppliedInCode | RenameNotApplied | NoAppliedCheck:
    """Check the source, destination and child module folders of a file rename."""
    old, new = read(move.old), read(move.new)
    if (isinstance(old, bytes) == isinstance(new, bytes)
            or not all(isinstance(read(folder), MissingFile) for folder in move.module_folders)):
        return NoAppliedCheck("rename")
    return AppliedInCode() if isinstance(new, bytes) else RenameNotApplied(move.old)


def applied_check(kind: str, before: str, after: str, path: str, read: FileReader) -> AppliedCheck:
    """Whether a finding's change is in the code that read reads."""
    if kind != "rename":
        return NoAppliedCheck(kind)
    intent = classify_rename(path, before, after)
    if isinstance(intent, UnparsedFileRenames):
        return RenameNotApplied(path)
    if isinstance(intent, FileRenamePlan):
        if reused_file_rename_paths(intent.moves):
            return RenameNotApplied(path)
        if not intent.companions:
            return file_move_applied(intent.first, read)
        for move in intent.moves:
            if not isinstance(file_move_applied(move, read), AppliedInCode):
                return RenameNotApplied(move.old)
        return AppliedInCode()
    rename = intent.pair
    source = read(path)
    # A file that is not there declares neither name.
    if isinstance(rename, BindingRename) or not isinstance(source, bytes):
        return NoAppliedCheck(kind)
    source_tokens = style_footprint.tokens(source.decode(errors="replace"))
    names = {token.value.removeprefix("r#") for token in source_tokens if token.kind == "identifier"}
    words = tuple(token.value for token in source_tokens)
    if names & NAME_MACROS or any(pair == ("[", "<") for pair in zip(words, words[1:])):
        return NoAppliedCheck(kind)
    if not names.intersection((rename.old, rename.new)):
        return NoAppliedCheck(kind)
    scope = _declaration_scope(words, path, rename)
    if isinstance(scope, UncertainScan):
        return NoAppliedCheck(kind)
    if any(words[index] == rename.old for index in scope.sites):
        return RenameNotApplied(path)
    new = frozenset(index for index in scope.sites if words[index] == rename.new)
    data_rename = (bool(new & scope.data_members) and "macro_rules" not in names
                   and all(words[index].removeprefix("r#") != rename.old for index in scope.data_members))
    if new and (rename.old not in names or data_rename):
        return AppliedInCode()
    return NoAppliedCheck(kind)
