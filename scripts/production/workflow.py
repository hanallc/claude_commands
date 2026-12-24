"""Read the words and workflow rules of the List."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Literal

from scripts.lib import cancellation, conf
from scripts.production.item_words import ItemMark, ItemState, ItemType, WorkStep


class Button(StrEnum):
    WORK_ON_NOW = "Work on now"
    ADD_TO_QUEUE = "Add to queue"


type Section = Literal["states", "marks", "types", "steps", "buttons"]
type Member = ItemState | ItemMark | ItemType | WorkStep | Button
_SECTIONS: Mapping[Section, tuple[Member, ...]] = {
    "states": tuple(ItemState),
    "marks": tuple(ItemMark),
    "types": tuple(ItemType),
    "steps": tuple(WorkStep),
    "buttons": tuple(Button),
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
        if isinstance(member, WorkStep):
            return self.shown("steps", member.value)
        if isinstance(member, Button):
            return self.shown("buttons", member.name.lower())
        return self.shown("types", member.name.lower())


def _fixed_word(member: Member) -> str:
    if isinstance(member, WorkStep):
        return "Working" if member is WorkStep.TASK_WORKING else member.value.capitalize()
    return member.value


# Standalone helpers and the base browser script use the repository words without a file read.
FIXED = Definition(MappingProxyType({
    (section, member.name.lower()): _fixed_word(member)
    for section, members in _SECTIONS.items() for member in members
}))


def _repository() -> conf.ConfigRead:
    return conf.read(conf.repository_root() / "config/workflow.conf")


def _text(live: conf.ConfigRead, values: Mapping[str, str], key: str) -> str:
    cancellation.check()
    if value := values.get(key):
        return value
    try:
        return live.text(key)
    except conf.Unusable:
        return _repository().text(key)


def read() -> Definition:
    """Use conf.read so a missing file or key gives a warning even in a private config folder."""
    live = conf.read("workflow")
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
            values = _repository().values(*names.values())
        words = {identity: _text(live, values, name) for identity, name in names.items()}
    return Definition(MappingProxyType(words))


@dataclass(frozen=True)
class Workflow:
    start: frozenset[str]
    steps: frozenset[str]
    end: frozenset[str]


@dataclass(frozen=True)
class Rules:
    by_type: Mapping[ItemType, str]
    workflows: Mapping[str, Workflow]
    marks: frozenset[ItemMark]


def _rule_values(source: conf.ConfigRead) -> dict[str, str]:
    types = (f"types.{kind.name.lower()}.workflow" for kind in ItemType)
    marks = (f"marks.{mark.name.lower()}.shown" for mark in ItemMark)
    workflows = (key for key in source.keys() if key.startswith("workflow."))
    return source.values(*types, *marks, *workflows, host_only_prefix="workflow.")


def read_rules() -> Rules:
    """Read fixed keys. A change to a shown word cannot change a rule."""
    live = conf.read("workflow")
    with cancellation.deferred_stops(), conf.one_read_per_file():
        cancellation.check()
        try:
            values = _rule_values(live)
        except conf.Unusable:
            values = _rule_values(_repository())

        def members(key: str) -> frozenset[str]:
            # Plan has no end state in the repository definition.
            if key == "workflow.plan.end" and not values.get(key):
                return frozenset()
            value = _text(live, values, key)
            return frozenset() if value == "none" else frozenset(part.strip() for part in value.split(","))

        by_type = {kind: _text(live, values, f"types.{kind.name.lower()}.workflow") for kind in ItemType}
        names = set(by_type.values())
        for key in values:
            match key.split("."):
                case ["workflow", name, "start" | "steps" | "end"]:
                    names.add(name)
                case _:
                    continue
        workflows: dict[str, Workflow] = {}
        for name in sorted(names):
            prefix = f"workflow.{name}"
            workflows[name] = Workflow(members(f"{prefix}.start"), members(f"{prefix}.steps"), members(f"{prefix}.end"))
        marks = frozenset(mark for mark in ItemMark if f"marks.{mark.name.lower()}.shown" in values)
    return Rules(MappingProxyType(by_type), MappingProxyType(workflows), marks)
