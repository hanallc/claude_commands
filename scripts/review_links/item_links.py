"""Link item numbers in HTML that the page already escaped."""

import heapq
import html
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple, Protocol
from urllib.parse import SplitResult, urlencode, urlsplit

from scripts.lib import conf
from scripts.production.list_destination import ListDestination
from scripts.production import item_changes, record_store, staff, list_records, the_list
from scripts.review_links import page_frame

_TAG_END = r"""(?:[^>"']|"[^"]*"|'[^']*')*>"""
_MARKUP = re.compile(
    r"<!--.*?-->|<(?P<skip>a|code|pre|script|style)(?=[\s>])" + _TAG_END + r".*?</(?P=skip)\s*>"
    + r"|</?(?P<tag>[a-z][\w:-]*)" + _TAG_END,
    re.IGNORECASE | re.DOTALL,
)
_LINE_TAGS = frozenset({"br", "div", "li", "p", "pre", "section", "h1", "h2", "h3", "h4", "h5", "h6"})
# A backtick in one of these blocks does not pair with a backtick in the next block.
_BLOCK_TAGS = _LINE_TAGS - {"br", "pre"} | {"dd", "dt", "summary", "td"}
_BACKTICK_RUN = re.compile(r"`+")
# A run of this length or more is a fence.
_FENCE_LENGTH = 3
_ADDRESS_TOKEN = re.compile(r"""[^\s<>"'`]+""")
_ADDRESS_MARKER = re.compile(
    r"""
    [/\\]
    | (?:(?P<start>^[\[({]*)|(?<=[\[({]))
      (?:&(?:quot|apos|\#(?:34|39|x22|x27));)*(?:\#[\w-]+|l?[0-9]+(?:[-–,][0-9]+)*)
      \.(?(start)[\w-]|[^\W\d_])
    | ^[\[(]*[a-z][a-z0-9+.-]*:[^.,:;!?)]
    | (?:^|(?<=[\w\])]))\?(?=[\w%#=])
    | (?<=[\w\])])\#(?=[\w%])
    """,
    re.IGNORECASE | re.VERBOSE,
)
# Allow only complete prose forms. A path or a filename around them keeps the token plain.
_PROSE_ADDRESS = re.compile(
    r"[\[(]*(?:see:\#\w[\w-]*|\#\w[\w-]*/\#\w[\w-]*)[\])!?.,;:]*", re.IGNORECASE)
_GROUP_ITEM_NUMBER = re.compile(r"[0-9]{3,}+")
# List 2517: '#' and a word that starts with a letter can name a tag. '&' keeps '&#x27;' out.
_TAG_REFERENCE = re.compile(r"(?<![\w#&])#(?P<tag>[^\W\d_][\w-]*)")
_INLINE_FORMAT = r"</?(?:b|em|i|mark|s|small|span|strong|u)(?=[\s>])" + _TAG_END
_FORMATTED_SPACE = r"(?:[ \t*_~]++|" + _INLINE_FORMAT + r")++"
_NON_ITEM_HASH = re.compile(
    r"(?<![\w#&])(?:color|pr|attempt|bug|step|runs?|issues|tickets?|pull" + _FORMATTED_SPACE + r"requests?"
    + r"|(?:github|(?<![.-])[\w.-]+/[\w.-]+)" + _FORMATTED_SPACE + r"issue)"
    + _FORMATTED_SPACE + r"(?P<hash>#[0-9]++)(?!\w)(?:/(?P<second>#[0-9]++)(?!\w))?",
    re.IGNORECASE,
)
_CSS_QUOTED_VALUE = (
    r"""(?:"[^"<\r\n]*+"|'[^'<\r\n]*+'"""
    + r"|(?P<quote>&(?:quot|apos|[#](?:34|39|x22|x27));)(?:(?!(?P=quote))[^<\r\n])*+(?P=quote))"
)
_CSS_DECLARATION = re.compile(
    r"""
    (?<![\w#&-])(?:(?:-[a-z]+-)?(?:background(?:-image)?|color|border(?:-[\w-]+)?|outline|fill|stroke
        |column-rule|box-shadow|filter|text-(?:shadow|decoration|emphasis|stroke)|[\w-]+-color)|--[\w-]+)
    [ \t]*:
    (?P<values>(?:
        --[\w-]+
        | [ \t,()+/*-]
        | [0-9]*\.?[0-9]+(?:%|(?:px|em|rem|vh|vw|deg|turn|s|ms)\b)?
        | \#[0-9a-f]{3,8}(?!\w)
        | \b(?:none|inset|thin|medium|thick|solid|dashed|dotted|double|transparent|currentcolor)\b
        | \b(?:url|linear-gradient|radial-gradient|drop-shadow|var|rgb|rgba|hsl|hsla)(?=\()
        | """ + _INLINE_FORMAT + "|" + _CSS_QUOTED_VALUE + r"""
    )++)[;}]
    """,
    re.IGNORECASE | re.VERBOSE,
)
_CSS_HASH = re.compile(r"#[0-9]+(?!\w)")
# The first alternatives match numbers that name no item. They have no group, so they give no link.
_REFERENCE = re.compile(
    r"""
    ^[ \t]*item[ \t]+(?P<heading>[0-9]+):
    | (?<![\w#&])(?:
        item[ \t]+[0-9]+[ \t]+of[ \t]+(?:the[ \t]+)?[0-9]+(?!\w)
        | item[ \t]+[0-9]{1,2}[ \t]+of[ \t]+(?:the[ \t]+)?plan\b
        | (?:review|adhoc|queue)[ \t]+item[ \t]+[0-9]{1,2}(?!\w)
        | (?-i:lists)\b
        | (?-i:list)[ \t]+[0-9]{1,2}(?!\w)
        | list[ \t]+[0-9]+[ \t]+times\b
        | lines?[ \t]+l[0-9]+(?:(?:[ \t]*[-–][ \t]*|[ \t]+to[ \t]+)l?[0-9]+(?!\w)
            |(?:[ \t]*,[ \t]*(?:and[ \t]+)?|[ \t]+and[ \t]+)l?[0-9]{1,3}(?!\w))*(?!\w)
        | l[0-9]{1,3}[-–]l?[0-9]{1,3}(?!\w)
        | issue[ \t]+\#[0-9]+(?!\w)(?=[ \t]+and[ \t]+(?:pr|pull[ \t]+request)[ \t]+\#)
        | (?<![:-])[\w:-]+[ \t]*=[ \t]*(?:["']|&(?:quot|apos|\#39|\#x27);)\#[0-9]+(?!\w)
        | (?<![.-])[\w-]+(?:\.[\w-]+)+[ \t]+l[0-9]+(?!\w)
        | l[0-9]+[ \t]+caches?\b
        | (?:items|lists)[ \t]+(?P<sequence>[0-9]++(?!\w)
            (?:(?:[ \t]*,[ \t]*(?:and[ \t]+)?|[ \t]+and[ \t]+)[0-9]++(?!\w|\.[0-9]))++)
        | items[ \t]+(?P<range>[0-9]+(?:[ \t]*[-–][ \t]*|[ \t]+to[ \t]+)[0-9]+)(?!\w|\.[0-9])
        | item[ \t]+(?P<pair>[0-9]+/[0-9]+)(?!\w|\.[0-9])
        | items[ \t]+(?P<single>[0-9]{3,})(?!\w|\.[0-9])
        | (?P<label>[#l][0-9]{2,})(?!\w|\.[0-9])
        | (?:item|list)[ \t]+(?P<number>[0-9]+)(?!\w|\.[0-9])
    )
    """,
    re.IGNORECASE | re.MULTILINE | re.VERBOSE,
)

NUMBER_STYLE = """
a.list-number-reference,.link-table .link-item>a{
 color:var(--accent);font-weight:600;text-decoration:none;font-variant-numeric:tabular-nums}
a.list-number-reference{font-size:inherit}
a.list-number-reference:is(:hover,:focus-visible){text-decoration:underline}
"""


class ItemLinkLocation(Enum):
    STUDIO_DIALOG = "open a card in Studio"
    STUDIO_ROW = "go to the item on the Studio page"
    REVIEW_DIALOG = "open a Studio card from Review or For you"
    STUDIO_PAGE = "go to the item in Studio"


@dataclass(frozen=True)
class ItemLinkTarget:
    keeper: str
    number: int
    title: str
    closed: bool

    def fragment(self, *, only_item: bool = False) -> str:
        fragment = page_frame.list_item_fragment(self.keeper, self.number, only_item=only_item)
        return fragment + "&reveal=1" if self.closed else fragment

    def studio_url(self, *, only_item: bool = False) -> str:
        return page_frame.STUDIO_PAGE_PATH + self.fragment(only_item=only_item)

    def review_dialog(self, label: str, *, style: str = "", only_item: bool = True) -> str:
        href = self.studio_url(only_item=only_item)
        return studio_dialog_link(href, label, title=self.title, style=style, review_overlay=True)


def item_target(keeper: staff.StaffId, item: list_records.ListItem | list_records.ListSummary) -> ItemLinkTarget:
    return ItemLinkTarget(keeper, item.number, item.title, item.state is list_records.ItemState.CLOSED)


def row_target(row: list_records.ScannedListRow) -> ItemLinkTarget:
    return item_target(row.keeper, row.item)


def change_link(key: str) -> str:
    """Return the item that holds a moved change. A change on no item has no address here."""
    if item_changes.moved():
        with item_changes.named((key,)):
            holder = item_changes.holder(key)
        if holder is not item_changes.NoChangeHolder.ABSENT:
            return row_target(holder).studio_url()
    return ""


class TextLinks(Protocol):
    """Give the items and the tags that a text can link."""

    @property
    def tags(self) -> frozenset[str]: ...

    def target(self, number: int) -> ItemLinkTarget | None: ...


@dataclass(frozen=True)
class LinkTargets:
    """Keep the items and the tags for texts that a page renders without a List read."""

    items: Mapping[int, ItemLinkTarget]
    tags: frozenset[str]

    def target(self, number: int) -> ItemLinkTarget | None:
        return self.items.get(number)


def named_items(numbers: set[int], members: staff.StaffSnapshot) -> dict[int, ItemLinkTarget]:
    """Resolve the named numbers across all List folders."""
    aliases: dict[Path, list[staff.StaffId]] = {}
    items = the_list.display_list_references(numbers, aliases=aliases)
    found = (item_target(keeper, item) for keeper, item in items)
    return item_link_targets(found, members, folder_aliases=aliases)


@dataclass
class CardLinks:
    """Read each target once when the card text names it."""

    members: staff.StaffSnapshot
    items: dict[int, ItemLinkTarget] = field(default_factory=dict)
    missing: set[int] = field(default_factory=set)

    def target(self, number: int) -> ItemLinkTarget | None:
        if number not in self.items and number not in self.missing:
            self.items.update(named_items({number}, self.members))
            if number not in self.items:
                self.missing.add(number)
        return self.items.get(number)

    @property
    def tags(self) -> frozenset[str]:
        return self.known_tags

    @cached_property
    def known_tags(self) -> frozenset[str]:
        return the_list.known_tags()


NO_ITEM_TARGETS = LinkTargets(MappingProxyType({}), frozenset())


def named_targets(links: TextLinks, numbers: Iterable[int], tags: Iterable[str]) -> tuple[ItemLinkTarget | str, ...]:
    """Select the items and the tags that get a link."""
    return (*(target for number in numbers if (target := links.target(number)) is not None),
            *(tag for tag in tags if tag in links.tags))


def select_old_item[Row: list_records.ScannedListRow](keys: frozenset[str], candidates: Iterable[Row]) -> Row:
    """Select one item for all the saved names of the same source."""
    def rank(row: Row) -> tuple[bool, bool, datetime, int]:
        item = row.item
        opened = item.opened if isinstance(item.opened, datetime) else datetime.min.replace(tzinfo=UTC)
        return item.state is not list_records.ItemState.CLOSED, not keys.isdisjoint(item.reviews), opened, item.number

    return max(candidates, key=rank)


@item_changes.session
def old_item_targets(rows: Iterable[list_records.ScannedListRow],
                     aliases: Iterable[tuple[str, str]] = (),
                     destinations: Iterable[tuple[str, ListDestination]] = (),
                     ) -> dict[str, list_records.ScannedListRow]:
    """Index stored keys once. Resolve each connected group of aliases once."""
    candidates: dict[str, list[list_records.ScannedListRow]] = {}
    neighbors: dict[str, set[str]] = {}
    by_destination: dict[ListDestination, list[str]] = {}
    def connect(left: str, right: str) -> None:
        if left and right and left != right:
            neighbors.setdefault(left, set()).add(right)
            neighbors.setdefault(right, set()).add(left)

    for left, right in aliases:
        connect(left, right)
    for key, destination in destinations:
        by_destination.setdefault(destination, []).append(key)
    for row in rows:
        item = row.item
        for key in item.reviews:
            candidates.setdefault(key, []).append(row)
        if by_destination:
            for key in by_destination.get(row.destination, ()):
                candidates.setdefault(key, []).append(row)
        if isinstance(question := item.native_question, list_records.NativeQuestionItem):
            candidates.setdefault(question.source_key, []).append(row)
        for report in list_records.item_reports(item):
            candidates.setdefault(report.evidence_key, []).append(row)
            if (report.kind is list_records.ReportKind.CHANGE and report.evidence_key in item.record_details
                    and item_changes.moved()):
                if report.submission_scope:
                    candidates.setdefault(report.submission_scope, []).append(row)
            else:
                connect(report.evidence_key, report.submission_scope)
            connect(report.evidence_key, report.original_evidence_key)

    result: dict[str, list_records.ScannedListRow] = {}
    for key, matches in candidates.items():
        if key in result or not key:
            continue
        if key not in neighbors and len(matches) == 1:
            result[key] = matches[0]
            continue
        group = {key}
        pending = [key]
        while pending:
            for alias in neighbors.get(pending.pop(), ()):
                if alias not in group:
                    group.add(alias)
                    pending.append(alias)
        selected = select_old_item(frozenset(group), (row for name in group for row in candidates.get(name, ())))
        for name in group:
            result[name] = selected
    return result


def item_link_targets(found: Iterable[ItemLinkTarget], members: staff.StaffSnapshot, *,
                      folder_aliases: Mapping[Path, Sequence[staff.StaffId]]) -> dict[int, ItemLinkTarget]:
    """Prefer the main List. Link a number from another folder only when it is unique."""
    keeper = record_store.configured_list_producer(conf.read_or_repository('console'), members)
    main_keepers: set[staff.StaffId] = set()
    if keeper is not None:
        main_keepers.add(keeper.id)
        for aliases in folder_aliases.values():
            if keeper.id in aliases:
                main_keepers.update(aliases)
                break
    main: dict[int, ItemLinkTarget] = {}
    other: dict[int, ItemLinkTarget] = {}
    ambiguous: set[int] = set()
    for target in found:
        if target.keeper in main_keepers:
            main[target.number] = target
        elif target.number in other:
            ambiguous.add(target.number)
        else:
            other[target.number] = target
    return {**{number: target for number, target in other.items() if number not in ambiguous}, **main}


@dataclass(frozen=True)
class ItemReference:
    start: int
    end: int
    number: int


@dataclass(frozen=True)
class TagReference:
    start: int
    end: int
    tag: str


@dataclass(frozen=True)
class BacktickSpan:
    start: int
    closing_start: int
    end: int


def _code_spans(runs: list[tuple[int, re.Match[str]]]) -> Iterator[BacktickSpan]:
    """Match each run with the next complete run of the same length. The number of a run names its block.

    A fence can continue into other blocks. A shorter run pairs only in its block.
    """
    next_run: dict[tuple[int, int], re.Match[str]] = {}
    closing_run: dict[int, re.Match[str]] = {}
    for block, run in reversed(runs):
        length = run.end() - run.start()
        pair = (length, block if length < _FENCE_LENGTH else 0)
        if pair in next_run:
            closing_run[run.start()] = next_run[pair]
        next_run[pair] = run
    end = 0
    for _, run in runs:
        if run.start() >= end and (closing := closing_run.get(run.start())) is not None:
            end = closing.end()
            yield BacktickSpan(run.start(), closing.start(), end)


def code_closing_offsets(text: str) -> Iterator[int]:
    """Find the closing code delimiters in plain text."""
    for span in _code_spans([(0, run) for run in _BACKTICK_RUN.finditer(text)]):
        yield span.closing_start


def _outside_addresses(pattern: re.Pattern[str], text: str, start: int, end: int) -> Iterator[re.Match[str]]:
    addresses = (token for token in _ADDRESS_TOKEN.finditer(text, start, end)
                 if _ADDRESS_MARKER.search(token[0]) and not _PROSE_ADDRESS.fullmatch(token[0]))
    address = next(addresses, None)
    for match in pattern.finditer(text, start, end):
        while address is not None and address.end() <= match.start():
            address = next(addresses, None)
        if address is None or address.start() >= match.end():
            yield match
        elif match.lastgroup == "pair" and address[0].rstrip(".,;:!?)]") == match["pair"]:
            yield match


def _label_spans(text: str, start: int, end: int, starts_line: bool) -> Iterator[tuple[int, int]]:
    for match in _outside_addresses(_REFERENCE, text, start, end):
        if match.lastgroup == "sequence":
            for number in _GROUP_ITEM_NUMBER.finditer(text, *match.span("sequence")):
                yield number.span()
        elif match.lastgroup in ("range", "pair"):
            # Match both ends before linking either one.
            ends = [number.span() for number in _GROUP_ITEM_NUMBER.finditer(text, *match.span(match.lastgroup))]
            if len(ends) == 2:
                yield from ends
        elif match["label"] is not None:
            yield match.span("label")
        elif match.lastgroup in ("number", "single"):
            yield match.span(match.lastgroup)
        elif match["heading"] is not None and match.start() == 0 and not starts_line:
            yield match.span("heading")


@dataclass(frozen=True)
class TextSegment:
    start: int
    end: int
    starts_line: bool
    block: int


def _text_references(text: str, segment: TextSegment, start: int, end: int) -> Iterator[ItemReference]:
    for first, last in _label_spans(text, start - segment.start, end - segment.start, segment.starts_line):
        try:
            number = int(text[first:last].lstrip("#Ll"))
        except ValueError:
            continue
        if number:
            yield ItemReference(segment.start + first, segment.start + last, number)


def _text_tags(text: str, segment: TextSegment, start: int, end: int) -> Iterator[TagReference]:
    for match in _outside_addresses(_TAG_REFERENCE, text, start - segment.start, end - segment.start):
        word = match["tag"]
        if not word[0].isalpha():
            continue
        for candidate in (word, word[:-1]) if word.endswith("-") else (word,):
            try:
                tag = list_records.Tag(candidate).text
            except list_records.ListError:
                continue
            yield TagReference(segment.start + match.start(), segment.start + match.start("tag") + len(candidate), tag)


def _text_segments(markup: str) -> Iterator[TextSegment]:
    start, starts_line, block = 0, True, 0
    for tag in _MARKUP.finditer(markup):
        text = markup[start:tag.start()]
        if text:
            yield TextSegment(start, tag.start(), starts_line, block)
        if "\n" in text:
            starts_line = not text.rsplit("\n", 1)[1].strip()
        elif text.strip():
            starts_line = False
        if (tag["tag"] or tag["skip"] or "").lower() in _LINE_TAGS:
            starts_line = True
        elif tag["skip"]:
            starts_line = False
        name = (tag["tag"] or "").lower()
        block += name in _BLOCK_TAGS
        start = tag.end()
    if start < len(markup):
        yield TextSegment(start, len(markup), starts_line, block)


def _references[R](markup: str, find: Callable[[str, TextSegment, int, int], Iterator[R]]) -> Iterator[R]:
    segments = list(_text_segments(markup))
    spans = _code_spans([(segment.block, run) for segment in segments
                         for run in _BACKTICK_RUN.finditer(markup, segment.start, segment.end)])
    code = next(spans, None)
    for segment in segments:
        text = markup[segment.start:segment.end]
        start = segment.start
        while code is not None and code.start < segment.end:
            if start < code.start:
                yield from find(text, segment, start, code.start)
            start = max(start, code.end)
            if code.end > segment.end:
                break
            code = next(spans, None)
        if start < segment.end:
            yield from find(text, segment, start, segment.end)


def _item_references(markup: str) -> Iterator[ItemReference]:
    excluded: set[int] = set()
    if "#" in markup:
        for context in _NON_ITEM_HASH.finditer(markup):
            excluded.add(context.start("hash"))
            if context["second"] is not None:
                excluded.add(context.start("second"))
        for declaration in _CSS_DECLARATION.finditer(markup):
            if "\n" not in declaration[0] and "\r" not in declaration[0]:
                excluded.update(match.start() for match in _CSS_HASH.finditer(markup, *declaration.span("values")))
    return (reference for reference in _references(markup, _text_references) if reference.start not in excluded)


def _tag_references(markup: str) -> Iterator[TagReference]:
    # Most texts name no tag. This search is much faster than the read of the text nodes.
    return _references(markup, _text_tags) if _TAG_REFERENCE.search(markup) else iter(())


def reference_numbers(markup: str) -> Iterator[int]:
    """Read item numbers from the same text nodes that can contain links."""
    for reference in _item_references(markup):
        yield reference.number


def reference_tags(markup: str) -> Iterator[str]:
    """Read the '#word' tag names from the same text nodes that can contain links."""
    for reference in _tag_references(markup):
        yield reference.tag


# A link with this attribute opens only the question box of its item.
ASK_LINK = " data-list-ask"


def studio_dialog_link(href: str, label: str, *, title: str = "", style: str = "", review_overlay: bool = False) -> str:
    """Render a link that opens a Studio item in a dialog."""
    hook = 'data-review-item-link=""' if review_overlay else 'data-list-linked-card'
    return (f'<a{style} {hook} aria-haspopup="dialog" href="{html.escape(href, quote=True)}"'
            + (f' title="{html.escape(title, quote=True)}"' if title else '') + f'>{label}</a>')


def _console_href(fragment: str) -> str:
    return "/console/?" + urlencode({"page": "studio", "at.studio": page_frame.STUDIO_PAGE_PATH + fragment})


def _tag_link(tag: str, label: str, location: ItemLinkLocation) -> str:
    # Only a page that shows the List can filter it in place.
    href, attributes = page_frame.list_tag_fragment(tag), " data-list-tag-link"
    if location not in (ItemLinkLocation.STUDIO_DIALOG, ItemLinkLocation.STUDIO_ROW):
        href, attributes = _console_href(href), ' target="_top"'
    return f'<a class="list-number-reference"{attributes} href="{html.escape(href, quote=True)}">{label}</a>'


def link_html(markup: str, links: TextLinks, location: ItemLinkLocation) -> str:
    """Link references in text nodes. Keep tags, links and code as they are."""
    if links is NO_ITEM_TARGETS:
        return markup
    parts: list[str] = []
    end = 0
    tags = _tag_references(markup)
    references = heapq.merge(_item_references(markup), tags, key=lambda reference: reference.start)
    for reference in references:
        # The exact tag precedes its shorter alternative at the same position.
        if reference.start < end:
            continue
        label = markup[reference.start:reference.end]
        if isinstance(reference, TagReference):
            if reference.tag in links.tags:
                parts.extend((markup[end:reference.start], _tag_link(reference.tag, label, location)))
                end = reference.end
            continue
        target = links.target(reference.number)
        if target is None:
            continue
        href = target.fragment()
        parts.append(markup[end:reference.start])
        if location is ItemLinkLocation.STUDIO_DIALOG:
            parts.append(studio_dialog_link(href, label, title=target.title, style=' class="list-number-reference"'))
        elif location is ItemLinkLocation.REVIEW_DIALOG:
            parts.append(target.review_dialog(label, style=' class="list-number-reference"'))
        else:
            frame = ""
            if location is ItemLinkLocation.STUDIO_PAGE:
                href = _console_href(href)
                frame = ' target="_top"'
            parts.append(f'<a class="list-number-reference"{frame} href="{html.escape(href, quote=True)}"'
                         + f' title="{html.escape(target.title, quote=True)}">{label}</a>')
        end = reference.end
    parts.append(markup[end:])
    return "".join(parts)


# The characters before the first scheme letter can belong to the previous URL.
ITEM_URL_BOUNDARY = re.compile(r'[\s<>"]|(?<![A-Za-z0-9+.-])[0-9+.-]*(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*)://')
BRACKETED_URL_HOST = re.compile(r"https?://[^/?#\[\]]*\[[^/?#\[\]]+\]", re.IGNORECASE)


class ItemUrlMatch(NamedTuple):
    start: int
    text: str
    address: SplitResult


def http_item_url_matches(text: str) -> Iterable[ItemUrlMatch]:
    if "://" not in text:
        return
    boundaries = ITEM_URL_BOUNDARY.finditer(text)
    boundary = next(boundaries, None)
    closers = code_closing_offsets(text) if "`" in text else iter(())
    closer = next(closers, None)
    while boundary is not None:
        piece, boundary = boundary, next(boundaries, None)
        scheme = piece["scheme"]
        if scheme is None or scheme.lower() not in ("http", "https"):
            continue
        start, end = piece.start("scheme"), len(text)
        if boundary is not None:
            end = boundary.start("scheme" if boundary["scheme"] is not None else 0)
        while closer is not None and closer < start:
            closer = next(closers, None)
        if closer is not None:
            end = min(end, closer)
        candidate = text[start:end]
        url = candidate.rstrip(".,):!?;]*'")
        if "[" in url and "]" not in url:
            host = BRACKETED_URL_HOST.match(candidate)
            if host:
                url = host[0]
        try:
            address = urlsplit(url)
        except ValueError:
            continue
        if address.hostname:
            yield ItemUrlMatch(start, url, address)


# A pasted file path: in quotes, bare with plain spaces up to a file name, or bare with backslash spaces.
# A bare path has two or more parts, so a command such as /new_item stays searchable.
# A cut title can end inside an open quote.
PASTED_PATH = re.compile("|".join((r"""(["'`])(?:file://)?(?:~/|/[^/\s"'`]+/)[^\n]*?(?:\1|$)""",
                                     r"(?<!\S)(?:file://)?(?:~/|/[^/\s]+/)[^\n]*?"
                                     + r"\.(?i:png|jpe?g|gif|webp|heic|pdf|mov|mp4|txt|log|md|json)(?![\w.])",
                                     r"(?<!\S)(?:file://)?(?:~/|/[^/\s]+/)(?:\\ |\S)*")))


def report_link(words: str) -> str:
    """Read the first web address or a pasted file path."""
    address = next(iter(http_item_url_matches(words)), None)
    if address:
        return address.text
    path = PASTED_PATH.search(words)
    if not path:
        return ""
    return path[0].strip("\"'`").rstrip(".,):;").replace(r"\ ", " ")
