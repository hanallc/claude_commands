"""Read the shown words of the List for one pass."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from scripts.lib import cancellation, conf
from scripts.production.list_records import ItemMark, ItemState, ItemType

type Section = Literal["states", "marks", "types"]
type Member = ItemState | ItemMark | ItemType
_SECTIONS: Mapping[Section, tuple[Member, ...]] = {
    "states": tuple(ItemState),
    "marks": tuple(ItemMark),
    "types": tuple(ItemType),
}


@dataclass(frozen=True)
class Definition:
    _words: Mapping[tuple[Section, str], str]

    def shown(self, section: Section, key: str) -> str:
        return self._words[section, key]

    def word(self, member: Member) -> str:
        if isinstance(member, ItemState):
            return self.shown("states", member.name.lower())
        if isinstance(member, ItemMark):
            return self.shown("marks", member.name.lower())
        return self.shown("types", member.name.lower())


# Standalone helpers and the base browser script use the saved words without a file read.
FIXED = Definition(MappingProxyType({
    (section, member.name.lower()): member.value
    for section, members in _SECTIONS.items() for member in members
}))


def read() -> Definition:
    """Use conf.read so a missing file or key gives a warning even in a private config folder."""
    live = conf.read("workflow")
    repository = conf.repository_root() / "config/workflow.conf"
    words: dict[tuple[Section, str], str] = {}
    with cancellation.deferred_stops(), conf.one_read_per_file():
        names: dict[tuple[Section, str], str] = {}
        for section, members in _SECTIONS.items():
            cancellation.check()
            for member in members:
                key = member.name.lower()
                cancellation.check()
                names[section, key] = f"{section}.{key}.shown"
        try:
            values = live.values(*names.values())
        except conf.Unusable:
            values = conf.read(repository).values(*names.values())
        for identity, name in names.items():
            cancellation.check()
            if word := values.get(name):
                words[identity] = word
                continue
            try:
                words[identity] = live.text(name)
            except conf.Unusable:
                words[identity] = conf.read(repository).text(name)
    return Definition(MappingProxyType(words))
