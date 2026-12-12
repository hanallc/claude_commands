"""Read which item a Rust file declares at a line, and every item a file declares.

A declaration is an item's keyword, its name and its owner: the impl or trait whose body holds it directly, else the
module level. Inline module names are not part of it, so an item that a split moves from `mod a { … }` into `a.rs`
keeps its declaration.
"""

from __future__ import annotations

from array import array

from bisect import bisect_right
from dataclasses import dataclass, replace
import difflib
import json
from enum import StrEnum
from functools import cached_property
from itertools import accumulate
import re
import zlib
from typing import Literal, cast

from scripts.style import style_footprint


def source_tokens(text: str) -> tuple[style_footprint.Token, ...]:
    """Read tokens without retaining source in the global tokenizer cache."""
    return style_footprint.tokenized_text.__wrapped__(text).tokens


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
class NoDeclarationAtLine:
    """No named item holds the line: it is in an impl header, a `use` item, or in no item, or the file ends before it."""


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


class DeclarationSite(StrEnum):
    HEADER = "item header"
    STATEMENT = "body statement"
    UNSUPPORTED_CHILD = "unsupported child declaration"
    UNREADABLE = "unreadable site"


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
    """A Rust file read once: its named items, and what a line needs to read as one of them."""

    # Every named item of the file, in file order. An item of an impl whose type is not a plain path is left out.
    declared_items: tuple[DeclaredItem, ...]
    _compressed_source: bytes
    # The span of each declared item, in the same order.
    _spans: tuple[_Span, ...]
    # The impls and `use` items: a line they hold most closely reads as no declaration.
    _others: tuple[_Span, ...]
    # The line of each word.
    _word_lines: array[int]
    _compressed_words: bytes
    _compressed_kinds: bytes
    _source_offsets: tuple[array[int], array[int]] | style_footprint.UnreadableTokenSpans

    @property
    def word_values(self) -> tuple[str, ...]:
        """Expand the stored words without scanning Rust source again."""
        return tuple(cast(list[str], json.loads(zlib.decompress(self._compressed_words))))

    @property
    def word_lines(self) -> array[int]:
        return self._word_lines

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

    def release_source(self) -> None:
        """Keep compact declaration facts after the current source work ends."""
        for name in ("source_lines", "_body_source", "source_token_spans", "normalized_token_spans", "body_readings",
                     "binding_readings"):
            if name in self.__dict__:
                del self.__dict__[name]

    def declaration_at(self, line: int) -> DeclaredItem | NoDeclarationAtLine:
        """The innermost item whose lines hold the line. A line with no token reads as the next line that has one."""
        target = next((number for number in self._word_lines if number >= line), 0)
        if not target:
            return NoDeclarationAtLine()
        holding: list[tuple[int, int, int, DeclaredItem | NoDeclarationAtLine]] = [
            (item.first_line, -item.last_line, span.keyword, item) for span, item in zip(self._spans, self.declared_items, strict=True)
            if item.first_line <= target <= item.last_line]
        holding.extend((self._word_lines[span.keyword], -self._word_lines[span.end], span.keyword, NoDeclarationAtLine())
                       for span in self._others if self._word_lines[span.keyword] <= target <= self._word_lines[span.end])
        if not holding:
            return NoDeclarationAtLine()
        return max(holding, key=lambda entry: entry[:3])[3]

    @cached_property
    def body_readings(self) -> dict[DeclaredItem, ReadableBody | UnreadableBody]:
        """Keep body results only while their parsed file remains live."""
        return {}

    @cached_property
    def binding_readings(self) -> dict[DeclaredItem, tuple[LocalBinding, ...]]:
        """Keep binding results only while their parsed file remains live."""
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

    def site_kind(self, item: DeclaredItem, line: int) -> DeclarationSite:
        """Separate item sites and function statements from unsupported child declarations."""
        if not item.first_line <= line <= item.last_line:
            return DeclarationSite.UNREADABLE
        if line <= item.keyword_line:
            return DeclarationSite.HEADER
        span = self._spans[self.declared_items.index(item)]
        if not isinstance(span.body, _Body) or span.body.close >= len(self._word_lines):
            return DeclarationSite.UNREADABLE
        if line <= self._word_lines[span.body.open]:
            return DeclarationSite.UNSUPPORTED_CHILD
        if line >= self._word_lines[span.body.close]:
            return DeclarationSite.UNREADABLE
        if item.declaration.keyword != "fn":
            return DeclarationSite.UNSUPPORTED_CHILD
        return DeclarationSite.STATEMENT

    def lexical_parent(self: DeclaredFile, item: DeclaredItem) -> DeclaredItem | NoDeclarationAtLine:
        """The nearest named item whose body encloses this item."""
        index = self.declared_items.index(item)
        span = self._spans[index]
        parents = [(other_span.keyword, other) for other, other_span in zip(self.declared_items, self._spans, strict=True)
                   if isinstance(other_span.body, _Body) and other_span.body.open < span.keyword < other_span.body.close]
        return max(parents, key=lambda pair: pair[0])[1] if parents else NoDeclarationAtLine()

    def binding_scope(self, owner: DeclaredItem, binding: LocalBinding) -> tuple[tuple[int, tuple[str, ...]], ...]:
        """Describe enclosing blocks by their sibling order and header words, excluding the function header."""
        span = self._spans[self.declared_items.index(owner)]
        if not isinstance(span.body, _Body):
            return ()
        words = self.word_values
        stack: list[int] = []
        children: dict[int, int] = {}
        signatures: dict[int, tuple[int, tuple[str, ...]]] = {}
        for index in range(span.body.open, min(span.body.close, len(words))):
            if words[index] == "{":
                if stack:
                    parent = stack[-1]
                    ordinal = children.get(parent, 0)
                    children[parent] = ordinal + 1
                    start = index
                    while start > parent + 1 and words[start - 1] not in (";", "{", "}"):
                        start -= 1
                    signatures[index] = (ordinal, words[start:index])
                stack.append(index)
            elif words[index] == "}" and stack:
                _ = stack.pop()
        blocks = tuple(signatures[index] for index in binding.scope[1:] if index in signatures)
        if isinstance(binding.closure, OwningClosure):
            context = binding.closure.context
            if isinstance(context, ClosureCallArgument):
                origin = ("call", *context.callee, str(context.argument))
            elif isinstance(context, ClosureInitializer):
                origin = ("initializer", context.binding)
            else:
                origin = ("unproved closure",)
            return blocks + ((binding.closure.ordinal, ("closure", *origin, *binding.closure.header)),)
        return blocks

    def local_bindings(self: DeclaredFile, owner: DeclaredItem) -> tuple[LocalBinding, ...]:
        """Read plain let names and closure parameters, without adding them to item identity searches."""
        span = self._spans[self.declared_items.index(owner)]
        if not isinstance(span.body, _Body):
            return ()
        words = self.word_values
        bindings: list[LocalBinding] = []
        braces: list[int] = []
        closure_end = -1
        closures: dict[tuple[int, ...], int] = {}
        contexts: dict[tuple[tuple[int, ...], ClosureContext], int] = {}
        for index in range(span.body.open, min(span.body.close, len(words))):
            word = words[index]
            if word == "{":
                braces.append(index)
            elif word == "}" and braces:
                _ = braces.pop()
            if word == "let":
                name_index = index + 1 + (words[index + 1:index + 2] == ("mut",))
                if (name_index + 1 < len(words) and style_footprint.IDENTIFIER.fullmatch(words[name_index])
                        and words[name_index + 1] in ("=", ":")):
                    bindings.append(LocalBinding(words[name_index], self._word_lines[name_index], tuple(braces)))
            if word in ("|", "||") and index > closure_end:
                if index and words[index - 1] in ("move", "=", "(", ","):
                    end = (index if word == "||" else next(
                        (cursor for cursor in range(index + 1, min(span.body.close, len(words))) if words[cursor] == "|"), index))
                    scope = tuple(braces)
                    ordinal = closures.get(scope, 0)
                    closures[scope] = ordinal + 1
                    start = index - 1 if words[index - 1] == "move" else index
                    closure = OwningClosure(ordinal, words[start:end + 1], _closure_context(words, braces[-1], start))
                    key = (scope, closure.context)
                    contexts[key] = contexts.get(key, 0) + 1
                    parameters = words[index + 1:end]
                    if parameters and all(part == "," or style_footprint.IDENTIFIER.fullmatch(part) for part in parameters):
                        for cursor in range(index + 1, end):
                            if words[cursor] != ",":
                                bindings.append(LocalBinding(words[cursor], self._word_lines[cursor], scope, closure))
                    closure_end = end
        return tuple(replace(binding, closure=replace(binding.closure, context=UnprovedClosureContext()))
                     if isinstance(binding.closure, OwningClosure) and contexts[(binding.scope, binding.closure.context)] != 1
                     else binding for binding in bindings)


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


def _reader_body_spans(value: object, tokens: tuple[style_footprint.TokenSpan, ...]
                       ) -> tuple[style_footprint.TokenSpan, ...] | style_footprint.UnreadableTokenSpans:
    if value == "unreadable":
        return style_footprint.UnreadableTokenSpans("the reader cannot locate normalized tokens")
    if value == "original":
        result = tokens
    else:
        spans: list[style_footprint.TokenSpan] = []
        for entry in _reader_values(value):
            fields = _reader_fields(entry)
            word = _reader_text(fields["value"])
            kind = _reader_text(fields["kind"])
            if kind not in ("identifier", "literal", "punctuation", "unknown"):
                raise ValueError("the declaration reader returned an unknown token kind")
            start = _reader_number(fields["start"])
            spans.append(style_footprint.TokenSpan(style_footprint.Token(word, kind), start, start + len(word)))
        result = tuple(spans)
    if any(span.token.kind == "unknown" for span in result):
        return style_footprint.UnreadableTokenSpans("the reader returned an unknown normalized token")
    return result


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
    file = DeclaredFile(items, zlib.compress(text.encode(), level=1), spans, others, token_lines,
                        archived_words, archived_kinds, offsets)
    body = value["body_tokens"]
    if body == "original":
        file.__dict__["normalized_source_tokens"] = (
            style_footprint.UnreadableTokenSpans("the reader returned an unknown normalized token")
            if isinstance(offsets, style_footprint.UnreadableTokenSpans)
            else NormalizedSourceTokens(archived_words, archived_kinds, offsets))
        return file
    normalized = _reader_body_spans(body, ())
    if isinstance(normalized, style_footprint.UnreadableTokenSpans):
        file.__dict__["normalized_source_tokens"] = normalized
    else:
        file.__dict__["normalized_source_tokens"] = NormalizedSourceTokens(
            zlib.compress(json.dumps(tuple(span.token.value for span in normalized), ensure_ascii=True).encode(), level=1),
            zlib.compress(json.dumps(tuple(span.token.kind for span in normalized)).encode(), level=1),
            (array("I", (span.start for span in normalized)), array("I", (span.end for span in normalized))))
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
    others: list[_Span] = []
    for index, span in spans.items():
        keyword = words[index]
        if keyword in {"impl", "use"}:
            others.append(span)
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
    return DeclaredFile(tuple(items), source, tuple(item_spans), tuple(others), array("I", lines),
                        archived_words, archived_kinds, offsets)


def moved_site_line(old: DeclaredFile, old_line: int, old_item: DeclaredItem, new: DeclaredFile, new_item: DeclaredItem) -> int:
    """The line of the new item that holds the old site line: a line of its own span, not of an item nested in it,
    whose stripped text is the old line's stripped text, nearest the old line's place below the keyword. Else the
    new item's keyword line.
    """
    site = old.source_lines[old_line - 1].strip() if 0 < old_line <= len(old.source_lines) else ""
    if not site:
        return new_item.keyword_line
    nested = [(item.first_line, item.last_line) for item in new.declared_items
              if item != new_item and new_item.first_line <= item.first_line and item.last_line <= new_item.last_line]
    matches = [number for number in range(new_item.first_line, min(new_item.last_line, len(new.source_lines)) + 1)
               if new.source_lines[number - 1].strip() == site and not any(first <= number <= last for first, last in nested)]
    offset = old_line - old_item.keyword_line
    return min(matches, key=lambda number: (abs(number - new_item.keyword_line - offset), number), default=new_item.keyword_line)


class StatementRefusal(StrEnum):
    TEXT_NOT_FOUND = "text not on a statement line of the moved function"
    TEXT_REPEATED = "text on more than one line of the moved function's body"


def statement_site(new: DeclaredFile, new_item: DeclaredItem, text: str) -> int | StatementRefusal:
    """The one body line of the new function whose code tokens hold the code tokens of the one-line text as one
    unbroken run, when it is a statement of the function itself, else why there is none. A line of an item nested in
    the body counts as a match, but it is not a statement of the function.

    Comments are not tokens, so a comment in the text or on the line does not count, and a string literal is one
    token, so a copy inside a string does not match. A text or file whose tokens cannot be read holds no match.
    """
    site = tuple(source_tokens(text)) if "\n" not in text.strip() else ()
    if not site or any(token.kind == "unknown" for token in site):
        return StatementRefusal.TEXT_NOT_FOUND
    offsets = tuple(accumulate((len(line) + 1 for line in new.source_lines), initial=0))
    by_line: dict[int, list[style_footprint.Token]] = {}
    try:
        spans = new.normalized_token_spans
    except style_footprint.UnreadableTokenSpans:
        return StatementRefusal.TEXT_NOT_FOUND
    for span in spans:
        by_line.setdefault(bisect_right(offsets, span.start), []).append(span.token)
    matches = [number for number in range(new_item.first_line, min(new_item.last_line, len(new.source_lines)) + 1)
               if new.site_kind(new_item, number) == DeclarationSite.STATEMENT
               and any(tuple(line[index:index + len(site)]) == site
                       for line in (by_line.get(number, []),) for index in range(len(line) - len(site) + 1))]
    if len(matches) > 1:
        return StatementRefusal.TEXT_REPEATED
    if not matches or new.declaration_at(matches[0]) != new_item:
        return StatementRefusal.TEXT_NOT_FOUND
    return matches[0]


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


@dataclass(frozen=True)
class NoOwningClosure:
    """The binding is not a closure parameter."""


@dataclass(frozen=True)
class ClosureCallArgument:
    """The callee path and argument slot that hold a closure."""

    callee: tuple[str, ...]
    argument: int


@dataclass(frozen=True)
class ClosureInitializer:
    """The named let initializer that holds a closure, including inside a call."""

    binding: str


@dataclass(frozen=True)
class UnprovedClosureContext:
    """The closure has no supported independent statement or call identity."""


ClosureContext = ClosureCallArgument | ClosureInitializer | UnprovedClosureContext


def _closure_context(words: tuple[str, ...], block: int, start: int) -> ClosureContext:
    """Read an enclosing call or named initializer independently of closure order."""
    stack: list[int] = []
    statement = block + 1
    for cursor in range(statement, start):
        word = words[cursor]
        if word in ("(", "[", "{"):
            stack.append(cursor)
        elif word in (")", "]", "}"):
            if not stack or words[stack.pop()] != {")": "(", "]": "[", "}": "{"}[word]:
                return UnprovedClosureContext()
            if word == "}" and not stack and words[statement:statement + 1] != ("let",):
                statement = cursor + 1
        elif word == ";" and not stack:
            statement = cursor + 1
    prefix = words[statement:start]
    if prefix[:1] == ("let",):
        name = 2 if prefix[1:2] == ("mut",) else 1
        if name + 1 >= len(prefix) or not style_footprint.IDENTIFIER.fullmatch(prefix[name]):
            return UnprovedClosureContext()
        assignment = name + 1
        if prefix[assignment] == ":":
            assignment += 1
            type_start = assignment
            brackets: list[str] = []
            while assignment < len(prefix):
                word = prefix[assignment]
                if word == "=" and not brackets:
                    break
                if word in ("(", "[", "{", "<"):
                    brackets.append(word)
                elif word in (")", "]", "}", ">"):
                    if not brackets or brackets.pop() != {")": "(", "]": "[", "}": "{", ">": "<"}[word]:
                        return UnprovedClosureContext()
                assignment += 1
            if brackets or assignment == type_start:
                return UnprovedClosureContext()
        if assignment < len(prefix) and prefix[assignment] == "=":
            return ClosureInitializer(prefix[name])
    if not stack or words[stack[-1]] != "(":
        return UnprovedClosureContext()
    opening = stack[-1]
    callee = opening - 1
    if callee < 0 or not style_footprint.IDENTIFIER.fullmatch(words[callee]):
        return UnprovedClosureContext()
    while (callee >= 2 and words[callee - 1] in ("::", ".")
           and style_footprint.IDENTIFIER.fullmatch(words[callee - 2])):
        callee -= 2
    argument, cursor = 0, opening + 1
    while cursor < start:
        if words[cursor] in ("(", "[", "{"):
            cursor = style_footprint.closing(words, cursor)
        elif words[cursor] == ",":
            argument += 1
        cursor += 1
    if words[start - 1] not in ("(", ","):
        return UnprovedClosureContext()
    return ClosureCallArgument(words[callee:opening], argument)


@dataclass(frozen=True)
class OwningClosure:
    """The parameter's closure, with its block order, header and independent call or binding context."""

    ordinal: int
    header: tuple[str, ...]
    context: ClosureContext


@dataclass(frozen=True)
class LocalBinding:
    name: str
    line: int
    # Brace words from the function body to this binding, for lexical comparisons.
    scope: tuple[int, ...]
    closure: OwningClosure | NoOwningClosure = NoOwningClosure()


@dataclass(frozen=True)
class NoLocalBinding:
    """The site is not one supported, unique binding declaration."""


@dataclass(frozen=True)
class UnreadableLocalBinding:
    """The line holds an unsupported or ambiguous binding pattern."""


def item_body(file: DeclaredFile, item: DeclaredItem) -> ReadableBody | UnreadableBody:
    if item not in file.body_readings:
        file.body_readings[item] = file.item_body(item)
    return file.body_readings[item]


@dataclass(frozen=True)
class NameSites:
    """An old body's source and the offsets of each code identifier that is the item's old name."""

    source: str
    sites: tuple[tuple[int, int], ...]


def name_sites(old: ReadableBody, before: str) -> NameSites | UnreadableBody:
    """Tokenize the old body once for every candidate that `preserved_body` compares it with."""
    source = "\n".join(old.lines)
    try:
        spans = source_spans(source)
    except style_footprint.UnreadableTokenSpans:
        return UnreadableBody()
    # A comment-only body needs no replacements; unreadable code supplies no proof.
    if not spans and source_tokens(source):
        return UnreadableBody()
    return NameSites(source, tuple((span.start, span.end) for span in spans
                                   if span.token.kind == "identifier" and span.token.value == before))


def preserved_body(old: NameSites | UnreadableBody, new: ReadableBody, after: str) -> int:
    """Count equal lines once, in order, after replacing only the renamed identifier."""
    if isinstance(old, UnreadableBody):
        return 0
    source = old.source
    fragments: list[str] = []
    cursor = 0
    for start, end in old.sites:
        fragments.extend((source[cursor:start], after))
        cursor = end
    fragments.append(source[cursor:])
    lines = tuple("".join(fragments).splitlines())
    lengths = [0] * (len(new.lines) + 1)
    for line in lines:
        previous = 0
        for index, other in enumerate(new.lines, 1):
            saved = lengths[index]
            lengths[index] = previous + 1 if line == other else max(lengths[index], lengths[index - 1])
            previous = saved
    return lengths[-1]


def source_diff(before: str, after: str) -> str:
    """A deterministic zero-context line diff, independent of any chosen target."""
    return "".join(difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True), n=0))


def mapped_site(diff: str, path: str, line: int, destination: DeclaredFile) -> MappedSite:
    """Map an old line by hunk offsets before inspecting a destination declaration."""
    if line < 1:
        return UnmappedSite(MappingFailure.OUTSIDE)
    offset = 0
    target = line
    hunks = tuple(re.finditer(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", diff, re.MULTILINE))
    if diff.strip() and not hunks:
        return UnmappedSite(MappingFailure.UNREADABLE)
    for match in hunks:
        old_start, old_count = int(match[1]), int(match[2] or "1")
        new_start, new_count = int(match[3]), int(match[4] or "1")
        if old_count and old_start <= line < old_start + old_count:
            if not new_count:
                return UnmappedSite(MappingFailure.DELETED)
            target = new_start + min(line - old_start, new_count - 1)
            break
        if (old_count and old_start + old_count <= line) or (not old_count and old_start < line):
            offset += new_count - old_count
        else:
            target = line + offset
            break
    else:
        target = line + offset
    if not 0 < target <= len(destination.source_lines):
        return UnmappedSite(MappingFailure.OUTSIDE)
    item = destination.declaration_at(target)
    if not isinstance(item, DeclaredItem):
        return MappedNoDeclaration(path, target)
    peers = [other for other in destination.declared_items
             if target in (other.first_line, other.keyword_line, other.last_line) and other != item]
    if peers:
        return UnmappedSite(MappingFailure.AMBIGUOUS)
    return MappedDeclaration(path, target, item.declaration)


def lexical_parent(file: DeclaredFile, item: DeclaredItem) -> DeclaredItem | NoDeclarationAtLine:
    return file.lexical_parent(item)


def local_bindings(file: DeclaredFile, owner: DeclaredItem) -> tuple[LocalBinding, ...]:
    if owner not in file.binding_readings:
        file.binding_readings[owner] = file.local_bindings(owner)
    return file.binding_readings[owner]


def binding_at(file: DeclaredFile, owner: DeclaredItem, line: int) -> LocalBinding | NoLocalBinding | UnreadableLocalBinding:
    bindings = [binding for binding in local_bindings(file, owner) if binding.line == line]
    if len(bindings) == 1:
        binding = bindings[0]
        if isinstance(binding.closure, OwningClosure):
            if isinstance(binding.closure.context, UnprovedClosureContext):
                return UnreadableLocalBinding()
        return binding
    text = file.source_lines[line - 1] if 0 < line <= len(file.source_lines) else ""
    words = tuple(token.value for token in source_tokens(text))
    if bindings or "let" in words or "|" in words:
        return UnreadableLocalBinding()
    return NoLocalBinding()
