"""Read List links for one card without loading all Review records."""

from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

from scripts.production import staff, the_list
from scripts.review_links import item_links


def named_items(numbers: set[int], members: staff.StaffSnapshot) -> dict[int, item_links.ItemLinkTarget]:
    """Resolve the named numbers across all List folders."""
    aliases: dict[Path, list[staff.StaffId]] = {}
    items = the_list.display_list_references(numbers, aliases=aliases)
    found = (item_links.item_target(keeper, item) for keeper, item in items)
    return item_links.item_link_targets(found, members, folder_aliases=aliases)


@dataclass
class CardLinks:
    """Read each target once when the card text names it."""

    members: staff.StaffSnapshot
    items: dict[int, item_links.ItemLinkTarget] = field(default_factory=dict)
    missing: set[int] = field(default_factory=set)

    def target(self, number: int) -> item_links.ItemLinkTarget | None:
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
