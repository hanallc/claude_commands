"""Describe review links in the history of a List item."""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from functools import cached_property
from textwrap import shorten
from types import MappingProxyType

from scripts.production import list_records, the_list
from scripts.review_links import review_items

NO_HOLDERS: Mapping[str, the_list.ReviewHolder] = MappingProxyType({})


def event(content: list_records.LogContent) -> list_records.LogContent:
    """Read an old link line only when every key has the saved form."""
    if isinstance(content, str):
        action, _, text = content.partition(": ")
        if action in ("Linked reviews", "Unlinked reviews"):
            keys = tuple(text.split(", "))
            if all("/" in key and "," not in key and not any(map(str.isspace, key)) for key in keys):
                return list_records.ReviewLinksChanged(action, keys)
    return content


def _titles(item: list_records.ListItem) -> dict[str, str]:
    return {report.evidence_key: report.words for report in list_records.item_reports(item)
            if report.kind is list_records.ReportKind.CHANGE and report.words}


def holders(item: list_records.ListItem) -> dict[str, the_list.ReviewHolder]:
    """Find other items only for links that need a label."""
    if item.question_kind is not list_records.NoQuestionItem.ORDINARY:
        return {}
    keys = {key for change in item.log if isinstance(link := event(change.what), list_records.ReviewLinksChanged)
            for key in link.keys}
    if not keys:
        return {}
    keys.difference_update(_titles(item))
    return the_list.review_holders(frozenset(keys), item.number) if keys else {}


def _kind(key: str) -> str:
    prefix, separator, _ = key.partition("/")
    if separator and prefix in ("investigation", "proposal", "efficiency", "question"):
        return prefix
    return "change" if review_items.change_key(key) else "old item"


def _count(kind: str, count: int) -> str:
    if count == 1:
        article = "an" if kind in ("investigation", "efficiency", "old item") else "a"
        return f"{article} {kind}"
    return f"{count} efficiencies" if kind == "efficiency" else f"{count} {kind}s"


class LinkLabels:
    """Index the change titles once for all link lines in a log."""

    def __init__(self, item: list_records.ListItem, holders: Mapping[str, the_list.ReviewHolder] = NO_HOLDERS) -> None:
        self.item: list_records.ListItem = item
        self.holders: Mapping[str, the_list.ReviewHolder] = holders

    @cached_property
    def titles(self) -> dict[str, str]:
        return _titles(self.item)

    def words(self, link: list_records.ReviewLinksChanged) -> str:
        """Give the plain text of one link line."""
        action = link.action.removesuffix(" reviews")
        if len(link.keys) == 1 and link.keys[0] in self.titles:
            return f"{action} change: {self.titles[link.keys[0]]}"
        counts: Counter[str] = Counter()
        other: list[str] = []
        for key in link.keys:
            if key in self.titles:
                counts["change"] += 1
            elif key in self.holders:
                holder = self.holders[key]
                other.append(f"List {holder.number} {shorten(holder.title, 72, placeholder='…')}")
            else:
                counts[_kind(key)] += 1
        parts = [_count(kind, count) for kind, count in counts.items()]
        return f"{action}: " + ", ".join(parts + other)
