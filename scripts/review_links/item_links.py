"""Link item numbers in HTML that the page already escaped."""

import html
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType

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


def link_html(markup: str, lookup: ItemLinkLookup, location: ItemLinkLocation) -> str:
    """Link references in text nodes. Keep tags, links and code as they are."""
    def link(match: re.Match[str]) -> str:
        digits = match["number"]
        if digits is None:
            return match[0]
        try:
            number = int(digits)
        except ValueError:
            return match[0]
        target = lookup(number)
        if target is None:
            return match[0]
        lead = match["lead"] or ""
        label = match[0][len(lead):]
        attrs = ' data-list-linked-card aria-haspopup="dialog"' if location is ItemLinkLocation.STUDIO_DIALOG else ''
        path = page_frame.STUDIO_PAGE_PATH if location is ItemLinkLocation.STUDIO_PAGE else ''
        href = html.escape(path + target.fragment(), quote=True)
        return (lead + f'<a class="list-number-reference"{attrs} href="{href}"'
                + f' title="{html.escape(target.title, quote=True)}">{label}</a>')

    return _REFERENCE.sub(link, markup)
