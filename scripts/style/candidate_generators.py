"""Describe rule candidates and check the scope of Rust allow attributes."""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import accumulate
from typing import Literal


@dataclass(frozen=True)
class CandidatesSpec:
    kind: str
    origin: str = ""  # style file the spec came from, for error messages
    pattern: str = ""
    exclude_pattern: str = ""
    globs: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    paths_exempt: tuple[str, ...] = ()
    structs: tuple[str, ...] = ()
    field_type_pattern: str = ""
    surface: Literal["whole", "partial", "unclassified"] = "unclassified"
    uncovered: str = ""


@dataclass(frozen=True)
class MaskedSource:
    lines: list[str]  # masked text, parallel to the original lines


_RAW_OPEN_RE = re.compile(r'b?r(#*)"')
_IDENT_CHAR_RE = re.compile(r"[A-Za-z0-9_]")


def mask_source(text: str) -> MaskedSource:
    """Blank out comments and string/char literal contents, keeping newlines.

    Handles line and nested block comments, plain/byte strings with escapes,
    raw strings (`r"..."`, `r#"..."#`), and char literals vs lifetimes.
    """
    out = list(text)
    n = len(text)

    def blank(a: int, b: int) -> None:
        for j in range(a, min(b, n)):
            if out[j] != "\n":
                out[j] = " "

    i = 0
    while i < n:
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if c == "/" and nxt == "/":
            j = text.find("\n", i)
            j = n if j == -1 else j
            blank(i, j)
            i = j
            continue
        if c == "/" and nxt == "*":
            depth = 1
            j = i + 2
            while j < n and depth:
                if text[j : j + 2] == "/*":
                    depth += 1
                    j += 2
                elif text[j : j + 2] == "*/":
                    depth -= 1
                    j += 2
                else:
                    j += 1
            blank(i, j)
            i = j
            continue
        if c in "br":
            prev = text[i - 1] if i > 0 else " "
            raw_match = _RAW_OPEN_RE.match(text, i)
            if raw_match is not None and _IDENT_CHAR_RE.match(prev) is None:
                closer = '"' + "#" * len(raw_match.group(1))
                j = text.find(closer, raw_match.end())
                j = n if j == -1 else j + len(closer)
                blank(i, j)
                i = j
                continue
        if c == '"':
            j = i + 1
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == '"':
                    break
                j += 1
            blank(i, j + 1)
            i = j + 1
            continue
        if c == "'":
            if nxt == "\\":
                j = text.find("'", i + 2)
                if j != -1 and j - i <= 12:
                    blank(i, j + 1)
                    i = j + 1
                    continue
            elif nxt and text[i + 2 : i + 3] == "'":
                blank(i, i + 3)
                i = i + 3
                continue
        i += 1
    return MaskedSource(lines="".join(out).splitlines())


_ITEM_TOKEN_RE = re.compile(r"(?:r#)?[A-Za-z_]\w*|\S")
_CLOSERS = {")": "(", "]": "[", "}": "{", ">": "<"}


def _find_item_body(lines: list[str], start_line: int, start_col: int) -> tuple[int, int] | None:
    """The `{` of an item's body in masked lines, at/after the position: the first `{` outside every `()`, `[]`,
    `{}` and generic `<>`, so a const block in `-> S<{ N }>`, `[u8; { N }]` or `where T: Tr<{ N }>` is not it. A
    `>` of `->` or `=>` closes nothing, and in `()` or `[]` no `<` or `>` counts. None when a `;`, `=`, `use` or,
    before a `where`, a `,` comes first outside them (an item with no body, an initializer, a use group, a field or a
    variant), when the brackets do not balance, or when `=>`, `|` or `if` follows the braces (a match arm's struct
    pattern)."""
    stack: list[str] = []
    clause = False
    col = start_col
    for idx in range(start_line, len(lines)):
        line = lines[idx]
        for match in _ITEM_TOKEN_RE.finditer(line, col):
            token = match.group()
            top = stack[-1] if stack else ""
            if top == "{":
                if token == "{":
                    stack.append(token)
                elif token == "}":
                    _ = stack.pop()
            elif token in {"<", ">"} and top in {"(", "["}:
                continue
            elif token == ">" and match.start() and line[match.start() - 1] in "-=":
                continue
            elif token in _CLOSERS:
                if top != _CLOSERS[token]:
                    return None
                _ = stack.pop()
            elif token in {"(", "[", "<"} or (token == "{" and stack):
                stack.append(token)
            elif token == "{":
                close = _find_body_close(lines, idx, match.start())
                if close is not None and _next_token(lines, close[0], close[1] + 1) in {"=", "|", "if"}:
                    return None
                return idx, match.start()
            elif top == "<" and token == ";":
                return None
            elif not stack and token == "where":
                clause = True
            elif not stack and (token in {";", "=", "use"} or (token == "," and not clause)):
                return None
        col = 0
    return None


def _find_body_close(lines: list[str], open_line: int, open_col: int) -> tuple[int, int] | None:
    """The position of the `}` that closes the `{` at (open_line, open_col), or None when none does."""
    depth = 0
    for idx in range(open_line, len(lines)):
        start = open_col if idx == open_line else 0
        for k, ch in enumerate(lines[idx][start:]):
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return idx, start + k
    return None


def _next_token(lines: list[str], line: int, col: int) -> str:
    """The first token at/after the position, or "" at the end of the text."""
    for idx in range(line, len(lines)):
        match = _ITEM_TOKEN_RE.search(lines[idx], col if idx == line else 0)
        if match is not None:
            return match.group()
    return ""


_ALLOW_RE = re.compile(r"#\[allow\(([^)]*?)\)\s*\]", re.S)
# An out-of-line module declaration brings another file's code into a scope.
_OTHER_FILE_RE = re.compile(r"\bmod\s+(?:r#)?[A-Za-z_]\w*\s*;")
# Any `include` word (a call, a use leaf, an alias source as in `use std::include as load;`, a path segment) can bring
# another file's code, and a `macro_rules!` or `macro` item outside a scope can emit code into it, so either word
# anywhere in the file makes no scope of the file local. A raw `r#include` counts; `include_str` is another word.
_UNREAD_CODE_RE = re.compile(r"\b(?:include|macro|macro_rules)\b")
_BOILERPLATE_LINTS = {
    "clippy::expect_used": ".expect(",
    "clippy::unwrap_used": ".unwrap(",
    "clippy::panic": "panic!",
}


@dataclass(frozen=True)
class BoilerplateAllow:
    """One `#[allow(...)]` attribute that names a tracked lint: where its `#` is, the tracked lints with zero matches
    of their pattern in the attribute's scope, and whether that scope is all in this file. The scope is the whole
    item after the attribute, through the `}` of its body (`_find_item_body`): its other attributes, signature,
    generics, where clause and body, so a const block in the signature is in it. A scope is not local when the item
    has no body (an out-of-line `mod x;`, where the generator reads the rest of the file), the item declares an
    out-of-line module, or the file holds any `include` word or a `macro_rules!` or `macro` item (`_UNREAD_CODE_RE`)."""

    line: int  # 1-based
    column: int  # 0-based
    stale: tuple[str, ...]
    local: bool


def boilerplate_allows(masked: MaskedSource) -> tuple[BoilerplateAllow, ...]:
    """Each tracked `#[allow(...)]` attribute of one masked file, with its stale lints."""
    result: list[BoilerplateAllow] = []
    masked_text = "\n".join(masked.lines)
    unread = _UNREAD_CODE_RE.search(masked_text) is not None
    line_starts = list(accumulate((len(line) + 1 for line in masked.lines), initial=0))
    for match in _ALLOW_RE.finditer(masked_text):
        lints = [part.strip() for part in match.group(1).replace("\n", " ").split(",")]
        tracked = [lint for lint in lints if lint in _BOILERPLATE_LINTS]
        if not tracked:
            continue
        attr_line = masked_text.count("\n", 0, match.start()) + 1
        attr_end_line = masked_text.count("\n", 0, match.end()) + 1
        attr_end_col = match.end() - (masked_text.rfind("\n", 0, match.end()) + 1)
        opened = _find_item_body(masked.lines, attr_end_line - 1, attr_end_col)
        close = None if opened is None else _find_body_close(masked.lines, *opened)
        # The whole item after the attribute: its other attributes, signature, generics, where clause and body.
        end = len(masked_text) if close is None else line_starts[close[0]] + close[1] + 1
        scope_text = masked_text[match.end() : end]
        result.append(BoilerplateAllow(
            line=attr_line,
            column=match.start() - (masked_text.rfind("\n", 0, match.start()) + 1),
            stale=tuple(lint for lint in tracked if _BOILERPLATE_LINTS[lint] not in scope_text),
            local=opened is not None and not unread and not _OTHER_FILE_RE.search(scope_text),
        ))
    return tuple(result)
