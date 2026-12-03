"""Link item numbers in HTML that the page already escaped."""

import html
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from urllib.parse import urlencode

from scripts.review_links import page_frame

_TAG_END = r"""(?:[^>"']|"[^"]*"|'[^']*')*>"""
_REFERENCE = re.compile(
    r"<!--.*?-->|<(?P<skip>a|code|pre|script|style)(?=[\s>])" + _TAG_END + r".*?</(?P=skip)\s*>"
    + r"|</?[a-z]" + _TAG_END + r"|(?P<ticks>`+).*?(?P=ticks)(?!`)"
    + r"|(?<![\w#&])(?:(?P<lead>(?:item|list)[ \t]+)|[#l])(?P<number>[0-9]+)(?!\w)",
    re.IGNORECASE | re.DOTALL,
)

NUMBER_STYLE = """
a.list-number-reference,.link-table .link-item>a{
 color:var(--accent);font-weight:600;text-decoration:none;font-variant-numeric:tabular-nums}
a.list-number-reference:is(:hover,:focus-visible){text-decoration:underline}
"""


class ItemLinkLocation(Enum):
    STUDIO_DIALOG = "open a card in Studio"
    STUDIO_PAGE = "go to the item in Studio"


@dataclass(frozen=True)
class ItemLinkTarget:
    keeper: str
    number: int
    title: str
    closed: bool

    def fragment(self) -> str:
        fragment = page_frame.list_item_fragment(self.keeper, self.number)
        return fragment + "&reveal=1" if self.closed else fragment


type ItemLinkLookup = Callable[[int], ItemLinkTarget | None]
NO_ITEM_TARGETS: Mapping[int, ItemLinkTarget] = MappingProxyType({})


def _reference_number(match: re.Match[str]) -> int:
    digits = match["number"]
    try:
        return int(digits) if digits is not None else 0
    except ValueError:
        return 0


def reference_numbers(markup: str) -> Iterator[int]:
    """Read item numbers from the same text nodes that can contain links."""
    for match in _REFERENCE.finditer(markup):
        if number := _reference_number(match):
            yield number


def link_html(markup: str, lookup: ItemLinkLookup, location: ItemLinkLocation) -> str:
    """Link references in text nodes. Keep tags, links and code as they are."""
    def link(match: re.Match[str]) -> str:
        number = _reference_number(match)
        if not number:
            return match[0]
        target = lookup(number)
        if target is None:
            return match[0]
        lead = match["lead"] or ""
        label = match[0][len(lead):]
        href = target.fragment()
        if location is ItemLinkLocation.STUDIO_DIALOG:
            attrs = ' data-list-linked-card aria-haspopup="dialog"'
        else:
            attrs = ' target="_top"'
            href = "/console/?" + urlencode({"page": "studio", "at.studio": page_frame.STUDIO_PAGE_PATH + href})
        href = html.escape(href, quote=True)
        return (lead + f'<a class="list-number-reference"{attrs} href="{href}"'
                + f' title="{html.escape(target.title, quote=True)}">{label}</a>')

    return _REFERENCE.sub(link, markup)
