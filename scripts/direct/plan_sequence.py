"""Read a sequenced plan of List items in document order (List 1103, rule 12).

Each line starts with "### Item 12 — <title>". A new line starts with "### Item — <title>".
"**Owner:** sleepy" names the staff member who does the work. None means the line omits Owner or specifies "none".
"**After:** item 12, item 14" names the items that a line waits for. Use "none" for no dependencies.
An After entry can name a line by its title in double quotes. The List holds the state of each item.
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass

from scripts.direct.plan_history import MARKDOWN_FENCE_PATTERN

_HEADING = re.compile(r"^ {0,3}#{1,3}[ \t][^\n]*$", re.MULTILINE)
_ITEM = re.compile(r" {0,3}###[ \t]+Item(?:\b|(?=[0-9]))(?:[ \t]*([1-9][0-9]*))?")
_LINE = re.compile(r"###[ \t]+Item(?:[ \t]+[1-9][0-9]*)?[ \t]+—[ \t]+(?P<title>\S.*?)[ \t]*")
_OWNER = re.compile(r"^\*\*Owner:\*\*(?P<name>[^\n]*)$", re.MULTILINE)
_AFTER = re.compile(r"^\*\*After:\*\*(?P<work>[^\n]*)$", re.MULTILINE)
_REFERENCE = re.compile(r'(?:item[ \t]+([1-9][0-9]*)|"([^"\n]+)")', re.IGNORECASE)
_AFTER_LIST = re.compile(rf'{_REFERENCE.pattern}(?:[ \t]*,[ \t]*{_REFERENCE.pattern})*', re.IGNORECASE)


@dataclass(frozen=True)
class UnreadLine:
    """The original heading and body of a line that does not follow the plan format."""

    text: str
    reason: str
    number: int | None


@dataclass(frozen=True)
class OrderProblem:
    """A line and the reason to change its number or dependencies."""

    title: str
    reason: str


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
    owner: str | None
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
    unread_lines: tuple[UnreadLine, ...]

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
        titles = Counter(line.title for line in self.lines)
        by_title = {line.title: number for line, number in zip(self.lines, given, strict=True)
                    if titles[line.title] == 1}
        text = self.text
        for parsed, number in reversed(tuple(zip(self.parsed, given, strict=True))):
            if any(isinstance(entry, LineTitle) and entry.title in by_title for entry in parsed.line.after):
                start, end = parsed.after_span
                text = f"{text[:start]} {_after_text(parsed.line.after, by_title)}{text[end:]}"
            if parsed.line.number is None:
                text = f"{text[:parsed.number_at]} {number}{text[parsed.number_at:]}"
        return text


def _after_text(after: tuple[int | LineTitle, ...], by_title: Mapping[str, int]) -> str:
    entries: list[str] = []
    for entry in after:
        if isinstance(entry, int):
            entries.append(f"item {entry}")
        elif entry.title in by_title:
            entries.append(f"item {by_title[entry.title]}")
        else:
            entries.append(f'"{entry.title}"')
    return ", ".join(entries)


def read(text: str) -> SequencedPlan:
    """Read the lines in order. Text inside a code fence is not a line."""
    fences = [range(fence.start(), fence.end()) for fence in MARKDOWN_FENCE_PATTERN.finditer(text)]
    headings = [heading for heading in _HEADING.finditer(text)
                if not any(heading.start() in fence for fence in fences)]
    ends = [heading.start() for heading in headings] + [len(text)]
    parsed: list[_ParsedLine] = []
    unread: list[UnreadLine] = []
    for heading, end in zip(headings, ends[1:], strict=True):
        item = _ITEM.match(heading[0])
        if item is None:
            continue
        result = _line(heading, text[heading.end():end], fences, int(item[1]) if item[1] else None)
        if isinstance(result, UnreadLine):
            unread.append(result)
        else:
            parsed.append(result)
    return SequencedPlan(text, tuple(parsed), tuple(unread))


def _line(heading: re.Match[str], body: str, fences: list[range], number: int | None) -> _ParsedLine | UnreadLine:
    def unread(reason: str) -> UnreadLine:
        return UnreadLine(heading[0] + body, reason, number)

    def fields(pattern: re.Pattern[str]) -> list[re.Match[str]]:
        return [field for field in pattern.finditer(body)
                if not any(heading.end() + field.start() in fence for fence in fences)]

    match = _LINE.fullmatch(heading[0])
    if match is None:
        return unread('Write "### Item — <title>" or "### Item <number> — <title>".')
    owners = fields(_OWNER)
    owner = owners[0]["name"].strip() if owners else None
    if len(owners) > 1 or owner == "":
        return unread('Use at most one "**Owner:** <staff name>" or "**Owner:** none" line.')
    found = fields(_AFTER)
    if len(found) != 1:
        return unread('Write one line with "**After:** item <number>" or "**After:** none".')
    after = _after(found[0]["work"])
    if after is None:
        return unread('Use "**After:** none" or separate "item <number>" entries and quoted titles with one comma.')
    line = PlanLine(number=number, title=match["title"], after=after,
                    owner=None if owner is None or owner.casefold() == "none" else owner, body=body)
    start, end = found[0].span("work")
    return _ParsedLine(line, heading.start() + heading[0].index("Item") + len("Item"),
                       (heading.end() + start, heading.end() + end))


def _after(words: str) -> tuple[int | LineTitle, ...] | None:
    words = words.strip()
    if words.casefold() == "none":
        return ()
    if not _AFTER_LIST.fullmatch(words):
        return None
    return tuple(int(entry[1]) if entry[1] else LineTitle(entry[2]) for entry in _REFERENCE.finditer(words))


def order_problems(plan: SequencedPlan) -> tuple[OrderProblem, ...]:
    """List repeated numbers, unresolved titles and lines that precede their dependencies."""
    problems: list[OrderProblem] = []
    titles = Counter(line.title for line in plan.lines)
    numbers = set(plan.numbers)
    earlier: set[int | LineTitle] = set()
    repeated: set[int] = set()
    for line in plan.lines:
        if line.number is not None and line.number in earlier and line.number not in repeated:
            problems.append(OrderProblem(line.title, f'More than one line has item {line.number}.'))
            repeated.add(line.number)
        precedes_work = False
        for entry in line.after:
            if isinstance(entry, LineTitle) and titles[entry.title] != 1:
                problems.append(OrderProblem(line.title,
                                             f'After names "{entry.title}", but {titles[entry.title]} lines have that title.'))
            elif entry not in earlier and (isinstance(entry, LineTitle) or entry in numbers):
                precedes_work = True
        if precedes_work:
            problems.append(OrderProblem(line.title, "This line comes before the work that it waits for."))
        earlier.add(LineTitle(line.title))
        if line.number is not None:
            earlier.add(line.number)
    return tuple(problems)
