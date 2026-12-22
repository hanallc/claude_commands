"""Read the shown words of the List for one pass."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from scripts.lib import cancellation, conf

type Section = Literal["states", "marks", "types"]
_KEYS: Mapping[Section, tuple[str, ...]] = {
    "states": ("new", "queued", "working", "answered", "scheduled", "delivered", "closed"),
    "marks": ("needs_me", "waiting_on_question", "new_answer", "blocked", "paused"),
    "types": ("bug", "enhancement", "feature", "investigation", "proposal", "question", "task", "scheduled", "plan"),
}


@dataclass(frozen=True)
class Definition:
    _words: Mapping[tuple[Section, str], str]

    def shown(self, section: Section, key: str) -> str:
        return self._words[section, key]


def read() -> Definition:
    """Use conf.read so a missing file or key gives a warning even in a private config folder."""
    live = conf.read("workflow")
    repository = conf.repository_root() / "config/workflow.conf"
    words: dict[tuple[Section, str], str] = {}
    with cancellation.deferred_stops(), conf.one_read_per_file():
        names: dict[tuple[Section, str], str] = {}
        for section, keys in _KEYS.items():
            cancellation.check()
            for key in keys:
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
