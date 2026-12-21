"""Read a sequenced plan: a document whose lines are List items in their order (List 1103, rule 12).

Each line starts with the heading "### Item 12 — <title>". A new line has no number: "### Item — <title>".
"**After:** item 12, item 14" names the items that a line waits for, or says "none". An After entry can name a line
with no number by its title in double quotes. The document holds no state: the List holds it.
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass

from scripts.direct.plan_history import MARKDOWN_FENCE_PATTERN

_HEADING = re.compile(r"^#{1,3}[ \t][^\n]*$", re.MULTILINE)
_ITEM = re.compile(r"###[ \t]+Item\b")
_LINE = re.compile(r"###[ \t]+Item(?P<number>[ \t]+[1-9][0-9]*)?[ \t]+—[ \t]+(?P<title>\S.*?)[ \t]*")
_AFTER = re.compile(r"^\*\*After:\*\*(?P<work>[^\n]*)$", re.MULTILINE)
_REFERENCE = re.compile(r'item[ \t]+(?P<number>[1-9][0-9]*)|"(?P<title>[^"\n]+)"', re.IGNORECASE)


class PlanError(ValueError):
    """The document does not follow the format of a sequenced plan."""


@dataclass(frozen=True)
class LineTitle:
    """An After entry that names a line of the same document by its title."""

    title: str


@dataclass(frozen=True)
class PlanLine:
    """One planned result. Its number is the number of its List item, or None before the first save."""

    number: int | None
    title: str
    after: tuple[int | LineTitle, ...]
    body: str


@dataclass(frozen=True)
class _ParsedLine:
    line: PlanLine
    number_at: int
    """The place of a new number, after the word Item."""
    after_span: tuple[int, int]


@dataclass(frozen=True)
class SequencedPlan:
    """One revision of the document."""

    text: str
    parsed: tuple[_ParsedLine, ...]

    @property
    def revision(self) -> str:
        """The name of this text. An approval names the revision that nate approved."""
        return hashlib.sha256(self.text.encode()).hexdigest()

    @property
    def lines(self) -> tuple[PlanLine, ...]:
        return tuple(parsed.line for parsed in self.parsed)

    @property
    def numbers(self) -> tuple[int, ...]:
        """The number of each line that has one, in the order of the lines."""
        return tuple(line.number for line in self.lines if line.number is not None)

    @property
    def without_number(self) -> tuple[PlanLine, ...]:
        """The lines that an edit outside the plan tool added. An approval makes no item for them."""
        return tuple(line for line in self.lines if line.number is None)

    @property
    def repeated_numbers(self) -> tuple[int, ...]:
        """The numbers that more than one line has. An approval makes each item once."""
        return tuple(number for number, count in Counter(self.numbers).items() if count > 1)

    def with_numbers(self, numbers: tuple[int, ...]) -> str:
        """Give each line with no number its number, in order, and put numbers in place of titles in After."""
        remaining = iter(numbers)
        given = [next(remaining) if line.number is None else line.number for line in self.lines]
        by_title = {line.title: number for line, number in zip(self.lines, given, strict=True)}
        text = self.text
        for parsed, number in reversed(tuple(zip(self.parsed, given, strict=True))):
            if any(isinstance(entry, LineTitle) for entry in parsed.line.after):
                start, end = parsed.after_span
                text = f"{text[:start]} {_after_text(parsed.line.after, by_title)}{text[end:]}"
            if parsed.line.number is None:
                text = f"{text[:parsed.number_at]} {number}{text[parsed.number_at:]}"
        return text


def _after_text(after: tuple[int | LineTitle, ...], by_title: Mapping[str, int]) -> str:
    return ", ".join(f"item {by_title[entry.title] if isinstance(entry, LineTitle) else entry}" for entry in after)


def read(text: str) -> SequencedPlan:
    """Read the lines in order. Text inside a code fence is not a line."""
    fences = [range(fence.start(), fence.end()) for fence in MARKDOWN_FENCE_PATTERN.finditer(text)]
    headings = [heading for heading in _HEADING.finditer(text)
                if not any(heading.start() in fence for fence in fences)]
    ends = [heading.start() for heading in headings[1:]] + [len(text)]
    return SequencedPlan(text, tuple(
        _line(heading, text[heading.end():end], [range(fence.start - heading.end(), fence.stop - heading.end())
                                                 for fence in fences])
        for heading, end in zip(headings, ends, strict=True) if _ITEM.match(heading[0])))


def _line(heading: re.Match[str], body: str, fences: list[range]) -> _ParsedLine:
    match = _LINE.fullmatch(heading[0])
    if match is None:
        raise PlanError(f'"{heading[0]}": write "### Item — <title>" for a new line, or "### Item <number> — <title>"')
    title = match["title"]
    found = [after for after in _AFTER.finditer(body) if not any(after.start() in fence for fence in fences)]
    if len(found) != 1:
        raise PlanError(f'"{title}": write one line "**After:** item <number>" or "**After:** none"')
    start, end = found[0].span("work")
    number = match["number"]
    return _ParsedLine(PlanLine(int(number) if number else None, title, _after(title, found[0]["work"]), body),
                       heading.start() + heading[0].index("Item") + len("Item"),
                       (heading.end() + start, heading.end() + end))


def _after(title: str, words: str) -> tuple[int | LineTitle, ...]:
    if words.strip().casefold() == "none":
        return ()
    entries = list(_REFERENCE.finditer(words))
    if not entries or _REFERENCE.sub("", words).replace(",", "").strip():
        raise PlanError(f'"{title}": After takes "none", or a list of "item <number>" and line titles in double quotes')
    return tuple(int(entry["number"]) if entry["number"] else LineTitle(entry["title"]) for entry in entries)


def check_order(plan: SequencedPlan) -> None:
    """Refuse a repeated number, a title that names no single line, and a line that waits for a later line."""
    if plan.repeated_numbers:
        raise PlanError(f"more than one line has item {plan.repeated_numbers[0]}; "
                        + 'write "### Item — <title>" for the new line')
    titles = Counter(line.title for line in plan.lines)
    numbers = set(plan.numbers)
    earlier: set[int | LineTitle] = set()
    for line in plan.lines:
        for entry in line.after:
            if isinstance(entry, LineTitle) and titles[entry.title] != 1:
                raise PlanError(f'"{line.title}": After names "{entry.title}", and {titles[entry.title]} lines have that title')
            if entry not in earlier and (isinstance(entry, LineTitle) or entry in numbers):
                raise PlanError(f'"{line.title}" comes before the work that it waits for; put it after that line')
        earlier.add(LineTitle(line.title))
        if line.number is not None:
            earlier.add(line.number)
