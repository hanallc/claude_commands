"""Name the declarations of a Rust file and read its tokens.

A declaration is an item's keyword, its name and its owner: the impl or trait whose body holds it directly, else the
module level. Inline module names are not part of it, so an item that a split moves from `mod a { … }` into `a.rs`
keeps its declaration.
"""

from __future__ import annotations

from array import array
from dataclasses import dataclass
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
class SourceTokens:
    """Keep the tokens and the token positions for one Rust file."""

    _compressed_words: bytes
    _compressed_kinds: bytes
    _source_offsets: tuple[array[int], array[int]] | style_footprint.UnreadableTokenSpans

    @property
    def word_values(self) -> tuple[str, ...]:
        """Expand the stored words without scanning Rust source again."""
        return tuple(cast(list[str], json.loads(zlib.decompress(self._compressed_words))))

    @cached_property
    def spans(self) -> tuple[style_footprint.TokenSpan, ...]:
        """Expand one shared token reading from compact values and source offsets."""
        if isinstance(self._source_offsets, style_footprint.UnreadableTokenSpans):
            raise style_footprint.UnreadableTokenSpans(str(self._source_offsets))
        kinds = cast(list[Literal["identifier", "literal", "punctuation", "unknown"]],
                     json.loads(zlib.decompress(self._compressed_kinds)))
        starts, ends = self._source_offsets
        return tuple(style_footprint.TokenSpan(style_footprint.Token(word, kind), start, end)
                     for word, kind, start, end in zip(self.word_values, kinds, starts, ends, strict=True))


def decode_source_tokens(archived_words: bytes, archived_kinds: bytes, starts: array[int]) -> SourceTokens:
    """Restore the tokens from the reader's compressed words and positions."""
    offsets: tuple[array[int], array[int]] | style_footprint.UnreadableTokenSpans
    if b'"unknown"' in zlib.decompress(archived_kinds):
        offsets = style_footprint.UnreadableTokenSpans("the reader returned an unknown token")
    else:
        words = cast(list[str], json.loads(zlib.decompress(archived_words)))
        offsets = starts, array("I", (start + len(word) for start, word in zip(starts, words, strict=True)))
    return SourceTokens(archived_words, archived_kinds, offsets)


def read_source_tokens(text: str) -> SourceTokens:
    """Tokenize the file once and keep its tokens and their positions."""
    tokenized = style_footprint.tokenized_text(text)
    try:
        located = source_spans(text)
        offsets: tuple[array[int], array[int]] | style_footprint.UnreadableTokenSpans = (
            array("I", (span.start for span in located)), array("I", (span.end for span in located)))
    except style_footprint.UnreadableTokenSpans as error:
        offsets = style_footprint.UnreadableTokenSpans(str(error))
    words = tuple(token.value for token in tokenized.tokens)
    archived_words = zlib.compress(json.dumps(words, ensure_ascii=True).encode(), level=1)
    archived_kinds = zlib.compress(json.dumps(tuple(token.kind for token in tokenized.tokens)).encode(), level=1)
    return SourceTokens(archived_words, archived_kinds, offsets)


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
