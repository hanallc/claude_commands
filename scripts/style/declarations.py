"""Read the declarations in a Rust file.

A declaration is an item's keyword, its name and its owner: the impl or trait whose body holds it directly, else the
module level. Inline module names are not part of it, so an item that a split moves from `mod a { … }` into `a.rs`
keeps its declaration.
"""

from __future__ import annotations

from array import array

from dataclasses import dataclass, replace
import json
from enum import StrEnum
from functools import cached_property
import zlib
from typing import Literal, cast

from scripts.style import style_footprint


def source_spans(text: str) -> tuple[style_footprint.TokenSpan, ...]:
    """Transfer token ownership from the tokenizer cache to the returned spans."""
    try:
        return style_footprint.token_spans(text)
    finally:
        style_footprint.tokenized_text.cache_clear()

# The keywords that declare an item directly in a module, trait or impl body.
ITEM_KEYWORDS = frozenset({"fn", "struct", "enum", "union", "trait", "type", "const", "static", "mod"})
# The items whose body is in braces; the other items end at their semicolon.
BRACED_KEYWORDS = frozenset({"fn", "struct", "enum", "union", "trait", "mod", "impl"})


def type_path(words: tuple[str, ...]) -> tuple[str, ...]:
    """Return the path segments from an impl header, or an empty tuple for an unreadable path."""
    finish = next((i for i, word in enumerate(words) if word in {"<", "where"}), len(words))
    path = words[:finish]
    readable = len(path) % 2 == 1 and all(
        word == "::" if i % 2 else style_footprint.IDENTIFIER.fullmatch(word) is not None for i, word in enumerate(path))
    return path[::2] if readable else ()


@dataclass(frozen=True)
class ModuleItem:
    """The item sits at a file's top level, in an inline module or in a function body."""


@dataclass(frozen=True)
class ImplOrTraitItem:
    """The item sits directly in an impl body or a trait body. name is the impl's type, or the trait's name.

    For a trait impl, the type is the path after `for`; name is its last segment.
    """

    name: str


Owner = ModuleItem | ImplOrTraitItem


@dataclass(frozen=True)
class Declaration:
    keyword: str
    name: str
    owner: Owner


def declaration_line(declaration: Declaration) -> str:
    """`<keyword> <name>`, or `<keyword> <owner>::<name>` for an item of an impl or trait."""
    owner = f"{declaration.owner.name}::" if isinstance(declaration.owner, ImplOrTraitItem) else ""
    return f"{declaration.keyword} {owner}{declaration.name}"


@dataclass(frozen=True)
class FileLevelImpl:
    """The impl header is outside every brace block."""


@dataclass(frozen=True)
class BlockScopedImpl:
    """The impl header sits at this word inside one or more brace blocks."""

    header_word: int


@dataclass(frozen=True)
class UnprovedImplPosition:
    """The site's words do not prove one import scope."""


ImplPosition = FileLevelImpl | BlockScopedImpl | UnprovedImplPosition


@dataclass(frozen=True)
class ImplementedTrait:
    """The readable path of the trait whose impl directly owns the item."""

    path: tuple[str, ...]
    arguments: tuple[str, ...] = ()
    position: ImplPosition = FileLevelImpl()

    def __post_init__(self) -> None:
        if not self.path:
            raise ValueError("an implemented trait needs a nonempty path")


@dataclass(frozen=True)
class NoImplementedTrait:
    """The item is not directly owned by a trait implementation."""


@dataclass(frozen=True)
class UnreadableImplementedTrait:
    """A trait impl owns the item, but its trait path cannot be read safely."""


TraitMembership = ImplementedTrait | NoImplementedTrait | UnreadableImplementedTrait


@dataclass(frozen=True)
class ImplementedType:
    """The complete readable type path and arguments from the owning impl header."""

    path: tuple[str, ...]
    arguments: tuple[str, ...] = ()
    position: ImplPosition = FileLevelImpl()


@dataclass(frozen=True)
class NoImplementedType:
    """The item is not directly owned by an impl."""


@dataclass(frozen=True)
class UnreadableImplementedType:
    """The owning impl's type cannot be read as a complete path and arguments."""


TypeMembership = ImplementedType | NoImplementedType | UnreadableImplementedType


@dataclass(frozen=True)
class DeclaredItem:
    """One named item and its lines: its keyword, its first owned attribute (else its keyword) and its end."""

    declaration: Declaration
    keyword_line: int
    first_line: int
    last_line: int
    implemented_trait: TraitMembership = NoImplementedTrait()
    # Members use their owning header's scope; other items use their own scope.
    import_position: ImplPosition = FileLevelImpl()
    implemented_type: TypeMembership = NoImplementedType()


@dataclass(frozen=True)
class _Body:
    """The words of an item's opening and closing brace."""

    open: int
    close: int


@dataclass(frozen=True)
class _NoBody:
    """The item ends at its semicolon, or is not a braced item."""


@dataclass(frozen=True)
class _Span:
    """The words of one item, impl or `use`, and its body."""

    keyword: int
    end: int
    body: _Body | _NoBody


def _span(words: tuple[str, ...], keyword: int) -> _Span:
    """Where the item at keyword ends: its body's closing brace, or the semicolon outside brackets that ends it."""
    braced = words[keyword] in BRACED_KEYWORDS
    cursor = keyword + 1
    generic_depth = 0
    while cursor < len(words):
        word = words[cursor]
        if word in {"(", "["}:
            cursor = style_footprint.closing(words, cursor)
        elif word == "<":
            generic_depth += 1
        elif word == ">" and generic_depth:
            generic_depth -= 1
        elif word == "{":
            end = style_footprint.closing(words, cursor)
            if braced and not generic_depth:
                return _Span(keyword, min(end, len(words) - 1), _Body(cursor, end))
            cursor = end
        elif word == ";":
            return _Span(keyword, cursor, _NoBody())
        cursor += 1
    return _Span(keyword, len(words) - 1, _NoBody())


@dataclass(frozen=True)
class _UnreadableImplOwner:
    """The implementing type is not a readable path; its direct members are left out."""


@dataclass(frozen=True)
class _ImplHeader:
    """The implementing type's name and the trait relationship read from one header."""

    owner: ImplOrTraitItem | _UnreadableImplOwner
    implemented_trait: TraitMembership
    implemented_type: TypeMembership


def _implemented_trait(words: tuple[str, ...]) -> ImplementedTrait | UnreadableImplementedTrait:
    """Read a trait path and its complete argument list without dropping trailing words."""
    path = type_path(words)
    if not path:
        return UnreadableImplementedTrait()
    start = len(path) * 2 - 1
    if start == len(words):
        return ImplementedTrait(path)
    if words[start] != "<" or words[-1] != ">":
        return UnreadableImplementedTrait()
    depth = 0
    brackets: list[str] = []
    for index in range(start, len(words)):
        word = words[index]
        if word in ("(", "[", "{"):
            brackets.append(word)
        elif word in (")", "]", "}"):
            if not brackets or brackets.pop() != {")": "(", "]": "[", "}": "{"}[word]:
                return UnreadableImplementedTrait()
        elif not brackets:
            depth += (word == "<") - (word == ">")
            if depth <= 0 and index != len(words) - 1:
                return UnreadableImplementedTrait()
    if depth or brackets or len(words[start:]) <= 2:
        return UnreadableImplementedTrait()
    return ImplementedTrait(path, words[start:])


def _impl_header(words: tuple[str, ...], span: _Span) -> _ImplHeader:
    """Split at `for` outside generic arguments, excluding the `for` of a higher-ranked bound.

    An unreadable implementing type still leaves out its direct members.
    """
    header = words[span.keyword + 1:span.body.open if isinstance(span.body, _Body) else span.end]
    depth, begin = 0, 0
    if header[:1] == ("<",):
        for index, word in enumerate(header):
            depth += (word == "<") - (word == ">")
            if not depth:
                begin = index + 1
                break
    depth, separator = 0, -1
    for index in range(begin, len(header)):
        depth += (header[index] == "<") - (header[index] == ">")
        if header[index] == "for" and not depth and header[index + 1:index + 2] != ("<",):
            separator = index
            break
    type_words = header[separator + 1:] if separator >= 0 else header[begin:]
    path = type_path(type_words)
    depth = 0
    type_end = len(type_words)
    for index, word in enumerate(type_words):
        depth += (word == "<") - (word == ">")
        if word == "where" and not depth:
            type_end = index
            break
    parsed_type = _implemented_trait(type_words[:type_end])
    implementing_type: TypeMembership = UnreadableImplementedType()
    if isinstance(parsed_type, ImplementedTrait):
        implementing_type = ImplementedType(parsed_type.path, parsed_type.arguments)
    trait_words = header[begin:separator] if separator >= 0 else ()
    trait: TraitMembership = NoImplementedTrait()
    if separator >= 0:
        trait = _implemented_trait(trait_words)
    return _ImplHeader(ImplOrTraitItem(path[-1]) if path else _UnreadableImplOwner(), trait, implementing_type)


@dataclass(frozen=True)
class NormalizedSourceTokens:
    """Keep normalized token values and offsets after temporary source indexes are released."""

    words: bytes
    kinds: bytes
    offsets: tuple[array[int], array[int]]

    def spans(self) -> tuple[style_footprint.TokenSpan, ...]:
        """Expand the reader's normalized tokens without scanning source."""
        words = cast(list[str], json.loads(zlib.decompress(self.words)))
        kinds = cast(list[Literal["identifier", "literal", "punctuation", "unknown"]],
                     json.loads(zlib.decompress(self.kinds)))
        starts, ends = self.offsets
        return tuple(style_footprint.TokenSpan(style_footprint.Token(word, kind), start, end)
                     for word, kind, start, end in zip(words, kinds, starts, ends, strict=True))


@dataclass(frozen=True)
class UnreadNormalizedSource:
    """The reader supplies no token reading for the normalized source."""


@dataclass(frozen=True)
class DeclaredFile:
    """Keep the named items and the token positions for one Rust file."""

    # Every named item of the file, in file order. An item of an impl whose type is not a plain path is left out.
    declared_items: tuple[DeclaredItem, ...]
    _compressed_source: bytes
    # The span of each declared item, in the same order.
    _spans: tuple[_Span, ...]
    _compressed_words: bytes
    _compressed_kinds: bytes
    _source_offsets: tuple[array[int], array[int]] | style_footprint.UnreadableTokenSpans

    @property
    def word_values(self) -> tuple[str, ...]:
        """Expand the stored words without scanning Rust source again."""
        return tuple(cast(list[str], json.loads(zlib.decompress(self._compressed_words))))

    @cached_property
    def source_token_spans(self) -> tuple[style_footprint.TokenSpan, ...]:
        """Expand one shared token reading from compact values and source offsets."""
        if isinstance(self._source_offsets, style_footprint.UnreadableTokenSpans):
            raise style_footprint.UnreadableTokenSpans(str(self._source_offsets))
        kinds = cast(list[Literal["identifier", "literal", "punctuation", "unknown"]],
                     json.loads(zlib.decompress(self._compressed_kinds)))
        starts, ends = self._source_offsets
        return tuple(style_footprint.TokenSpan(style_footprint.Token(word, kind), start, end)
                     for word, kind, start, end in zip(self.word_values, kinds, starts, ends, strict=True))

    @cached_property
    def normalized_source_tokens(self) -> NormalizedSourceTokens | style_footprint.UnreadableTokenSpans | UnreadNormalizedSource:
        """The reader can supply normalized tokens without a Python source scan."""
        return UnreadNormalizedSource()

    @cached_property
    def normalized_token_spans(self) -> tuple[style_footprint.TokenSpan, ...]:
        """Share original offsets when line normalization leaves token positions unchanged."""
        reading = self.normalized_source_tokens
        if isinstance(reading, style_footprint.UnreadableTokenSpans):
            raise style_footprint.UnreadableTokenSpans(str(reading))
        if isinstance(reading, NormalizedSourceTokens):
            return reading.spans()
        source = zlib.decompress(self._compressed_source).decode()
        normalized = "\n".join(self.source_lines)
        if source.startswith(normalized) and not source[len(normalized):].strip("\n"):
            return self.source_token_spans
        return source_spans(normalized)

    @cached_property
    def source_lines(self) -> tuple[str, ...]:
        return tuple(zlib.decompress(self._compressed_source).decode().splitlines())

    @cached_property
    def body_readings(self) -> dict[DeclaredItem, ReadableBody | UnreadableBody]:
        """Keep body results only while their parsed file remains live."""
        return {}

    @cached_property
    def _body_offsets(self) -> tuple[array[int], array[int]] | style_footprint.UnreadableTokenSpans:
        """Keep integer offsets without retaining token objects or source text."""
        reading = self.normalized_source_tokens
        if isinstance(reading, NormalizedSourceTokens):
            return reading.offsets
        if isinstance(reading, style_footprint.UnreadableTokenSpans):
            return reading
        source = zlib.decompress(self._compressed_source).decode()
        normalized = "\n".join(self.source_lines)
        if source.startswith(normalized) and not source[len(normalized):].strip("\n"):
            return self._source_offsets
        try:
            spans = self.normalized_token_spans
        except style_footprint.UnreadableTokenSpans as error:
            return style_footprint.UnreadableTokenSpans(str(error))
        return array("I", (span.start for span in spans)), array("I", (span.end for span in spans))

    @cached_property
    def _body_source(self) -> str:
        return "\n".join(self.source_lines)

    def item_body(self: DeclaredFile, item: DeclaredItem) -> ReadableBody | UnreadableBody:
        """Read only source inside this item's braces, including comments and header-line fragments."""
        index = self.declared_items.index(item)
        body = self._spans[index].body
        if not isinstance(body, _Body):
            return UnreadableBody()
        offsets = self._body_offsets
        if isinstance(offsets, style_footprint.UnreadableTokenSpans):
            return UnreadableBody()
        starts, ends = offsets
        if body.close >= len(starts):
            return UnreadableBody()
        source = self._body_source[ends[body.open]:starts[body.close]]
        return ReadableBody(tuple(line for line in source.splitlines() if line.strip()))

def _reader_fields(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("the declaration reader requires an object")
    return cast(dict[str, object], value)


def _reader_values(value: object) -> list[object]:
    if not isinstance(value, list):
        raise ValueError("the declaration reader requires an array")
    return cast(list[object], value)


def _reader_number(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("the declaration reader requires a nonnegative integer")
    return value


def _reader_text(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("the declaration reader requires text")
    return value


def _reader_position(value: object) -> ImplPosition:
    if value == "file_level":
        return FileLevelImpl()
    if value == "unproved":
        return UnprovedImplPosition()
    return BlockScopedImpl(_reader_number(_reader_fields(value)["block_scoped"]))


def _reader_trait(value: object) -> TraitMembership:
    if value == "none":
        return NoImplementedTrait()
    if value == "unreadable":
        return UnreadableImplementedTrait()
    fields = _reader_fields(value)
    return ImplementedTrait(tuple(_reader_text(part) for part in _reader_values(fields["path"])),
                            tuple(_reader_text(part) for part in _reader_values(fields["arguments"])),
                            _reader_position(fields["position"]))


def _reader_type(value: object) -> TypeMembership:
    membership = _reader_trait(value)
    if isinstance(membership, NoImplementedTrait):
        return NoImplementedType()
    if isinstance(membership, UnreadableImplementedTrait):
        return UnreadableImplementedType()
    return ImplementedType(membership.path, membership.arguments, membership.position)


def _reader_span(value: object) -> _Span:
    fields = _reader_fields(value)
    body = fields["body"]
    if body == "none":
        return _Span(_reader_number(fields["keyword"]), _reader_number(fields["end"]), _NoBody())
    bounds = _reader_fields(body)
    return _Span(_reader_number(fields["keyword"]), _reader_number(fields["end"]),
                 _Body(_reader_number(bounds["open"]), _reader_number(bounds["close"])))


def _reader_body_tokens(value: object) -> NormalizedSourceTokens | style_footprint.UnreadableTokenSpans:
    if value == "unreadable":
        return style_footprint.UnreadableTokenSpans("the reader cannot locate normalized tokens")
    words: list[str] = []
    kinds: list[str] = []
    starts, ends = array("I"), array("I")
    for entry in _reader_values(value):
        if isinstance(entry, list):
            word_value, kind_value, start_value, _ = cast(list[object], entry)
        else:
            fields = _reader_fields(entry)
            word_value, kind_value, start_value = fields["value"], fields["kind"], fields["start"]
        word, kind = _reader_text(word_value), _reader_text(kind_value)
        if kind not in ("identifier", "literal", "punctuation", "unknown"):
            raise ValueError("the declaration reader returned an unknown token kind")
        start = _reader_number(start_value)
        words.append(word)
        kinds.append(kind)
        starts.append(start)
        ends.append(start + len(word))
    if "unknown" in kinds:
        return style_footprint.UnreadableTokenSpans("the reader returned an unknown normalized token")
    return NormalizedSourceTokens(zlib.compress(json.dumps(words, ensure_ascii=True).encode(), level=1),
                                  zlib.compress(json.dumps(kinds).encode(), level=1), (starts, ends))


def decode_reader_items(value: dict[str, object]) -> tuple[DeclaredItem, ...]:
    """Read declaration metadata without expanding source tokens."""
    items: list[DeclaredItem] = []
    for entry in _reader_values(value["items"]):
        fields = _reader_fields(entry)
        owner = fields["owner"]
        items.append(DeclaredItem(
            Declaration(_reader_text(fields["keyword"]), _reader_text(fields["name"]),
                        ModuleItem() if owner == "module" else ImplOrTraitItem(_reader_text(_reader_fields(owner)["impl_or_trait"]))),
            _reader_number(fields["keyword_line"]), _reader_number(fields["first_line"]),
            _reader_number(fields["last_line"]), _reader_trait(fields["implemented_trait"]),
            _reader_position(fields["import_position"]), _reader_type(fields["implemented_type"])))
    return tuple(items)


def decode_reader_fact(text: str, value: dict[str, object], archived_words: bytes, archived_kinds: bytes,
                       starts: array[int], token_lines: array[int]) -> DeclaredFile:
    """Restore a file with the reader's compressed words and positions."""
    items = decode_reader_items(value)
    spans = tuple(_reader_span(span) for span in _reader_values(value["spans"]))
    others = tuple(_reader_span(span) for span in _reader_values(value["others"]))
    if len(spans) != len(items):
        raise ValueError("the declaration reader returned different item and span counts")
    if any(span.keyword >= len(starts) or span.end >= len(starts) for span in (*spans, *others)):
        raise ValueError("the declaration reader returned a span outside the tokens")
    if len(token_lines) != len(starts):
        raise ValueError("the declaration reader returned different token and line counts")
    offsets: tuple[array[int], array[int]] | style_footprint.UnreadableTokenSpans
    if b'"unknown"' in zlib.decompress(archived_kinds):
        offsets = style_footprint.UnreadableTokenSpans("the declaration reader returned an unknown token")
    else:
        words = cast(list[str], json.loads(zlib.decompress(archived_words)))
        offsets = starts, array("I", (start + len(word) for start, word in zip(starts, words, strict=True)))
    file = DeclaredFile(items, zlib.compress(text.encode(), level=1), spans,
                        archived_words, archived_kinds, offsets)
    body = value["body_tokens"]
    if body == "original":
        file.__dict__["normalized_source_tokens"] = (
            style_footprint.UnreadableTokenSpans("the reader returned an unknown normalized token")
            if isinstance(offsets, style_footprint.UnreadableTokenSpans)
            else NormalizedSourceTokens(archived_words, archived_kinds, offsets))
        return file
    file.__dict__["normalized_source_tokens"] = _reader_body_tokens(body)
    return file


def read_declarations(text: str) -> DeclaredFile:
    """Tokenize the file once and read its named items."""
    tokenized = style_footprint.tokenized_text(text)
    try:
        located = source_spans(text)
        offsets: tuple[array[int], array[int]] | style_footprint.UnreadableTokenSpans = (
            array("I", (span.start for span in located)), array("I", (span.end for span in located)))
    except style_footprint.UnreadableTokenSpans as error:
        offsets = style_footprint.UnreadableTokenSpans(str(error))
    words = tuple(token.value for token in tokenized.tokens)
    lines = tokenized.lines
    starts = style_footprint.item_starts(words)
    owners = style_footprint.attribute_owners(words)
    first_attribute: dict[int, int] = {}
    for start, keyword in sorted(owners.items(), reverse=True):
        first_attribute[keyword] = start
    spans = {index: _span(words, index) for index, word in enumerate(words)
             if index in starts and (word in ITEM_KEYWORDS or word in {"impl", "use"})}
    body_headers = {span.body.open: index for index, span in spans.items() if isinstance(span.body, _Body)}
    # A member must sit directly in its impl's braces, including when other blocks hold nested items.
    enclosing: dict[int, int] = {}
    braces: list[int] = []
    for index, word in enumerate(words):
        if index in spans and braces:
            enclosing[index] = braces[-1]
        if word == "{":
            braces.append(index)
        elif word == "}" and braces:
            _ = braces.pop()
    # The bodies that own their items directly: each impl's type name and each trait's name.
    owning: list[tuple[_Body, ImplOrTraitItem | _UnreadableImplOwner, TraitMembership, TypeMembership]] = []
    for index, span in spans.items():
        if isinstance(span.body, _Body) and words[index] == "impl":
            header = _impl_header(words, span)
            membership = header.implemented_trait
            if isinstance(membership, ImplementedTrait) and index in enclosing:
                membership = replace(membership, position=BlockScopedImpl(index))
            implementing_type = header.implemented_type
            if isinstance(implementing_type, ImplementedType) and index in enclosing:
                implementing_type = replace(implementing_type, position=BlockScopedImpl(index))
            owning.append((span.body, header.owner, membership, implementing_type))
        elif isinstance(span.body, _Body) and words[index] == "trait" and index + 1 < len(words):
            owning.append((span.body, ImplOrTraitItem(words[index + 1]), NoImplementedTrait(), NoImplementedType()))
    item_spans: list[_Span] = []
    items: list[DeclaredItem] = []
    for index, span in spans.items():
        keyword = words[index]
        if keyword in {"impl", "use"}:
            continue
        offset = 2 if keyword == "static" and words[index + 1:index + 2] == ("mut",) else 1
        name = words[index + offset] if index + offset < len(words) else ""
        # `const fn` is a function, and `const _` names no item.
        if name in {"", "_", "fn"} or not style_footprint.IDENTIFIER.fullmatch(name):
            continue
        owner: Owner = ModuleItem()
        trait: TraitMembership = NoImplementedTrait()
        implementing_type: TypeMembership = NoImplementedType()
        for body, member_owner, membership, member_type in owning:
            if body.open == enclosing.get(index):
                if isinstance(member_owner, _UnreadableImplOwner):
                    break
                owner = member_owner
                trait = membership
                implementing_type = member_type
        else:
            import_header = body_headers[enclosing[index]] if isinstance(owner, ImplOrTraitItem) else index
            position: ImplPosition = BlockScopedImpl(import_header) if import_header in enclosing else FileLevelImpl()
            item_spans.append(span)
            items.append(DeclaredItem(Declaration(keyword, name, owner), lines[index],
                                      lines[first_attribute.get(index, index)], lines[span.end], trait, position, implementing_type))
    source = zlib.compress(text.encode(), level=1)
    archived_words = zlib.compress(json.dumps(words, ensure_ascii=True).encode(), level=1)
    archived_kinds = zlib.compress(json.dumps(tuple(token.kind for token in tokenized.tokens)).encode(), level=1)
    return DeclaredFile(tuple(items), source, tuple(item_spans),
                        archived_words, archived_kinds, offsets)


class StatementRefusal(StrEnum):
    TEXT_NOT_FOUND = "text not on a statement line of the moved function"
    TEXT_REPEATED = "text on more than one line of the moved function's body"


class MappingFailure(StrEnum):
    DELETED = "source site deleted"
    UNREADABLE = "source mapping unreadable"
    AMBIGUOUS = "several declarations own mapped site"
    OUTSIDE = "mapped site outside destination"


@dataclass(frozen=True)
class MappedDeclaration:
    path: str
    line: int
    declaration: Declaration


@dataclass(frozen=True)
class MappedNoDeclaration:
    path: str
    line: int


@dataclass(frozen=True)
class UnmappedSite:
    reason: MappingFailure


MappedSite = MappedDeclaration | MappedNoDeclaration | UnmappedSite


@dataclass(frozen=True)
class ReadableBody:
    lines: tuple[str, ...]


@dataclass(frozen=True)
class UnreadableBody:
    """The item has no complete braced body."""


def item_body(file: DeclaredFile, item: DeclaredItem) -> ReadableBody | UnreadableBody:
    if item not in file.body_readings:
        file.body_readings[item] = file.item_body(item)
    return file.body_readings[item]


@dataclass(frozen=True)
class NameSites:
    """An old body's source and the offsets of each code identifier that is the item's old name."""

    source: str
    sites: tuple[tuple[int, int], ...]
