"""Decide what a newer List press does to an older press of the same browser that arrives after it."""
from __future__ import annotations

from enum import IntEnum
from typing import TypedDict


class ListPress(TypedDict):
    action: str
    item: str
    scope: str
    producer: str
    """The producer whose top priority the press sets. Other presses keep this empty."""
    tag: str
    """The tag that the press adds or removes. Other presses keep this empty."""
    starts_work: bool
    """Top starts the work of some items."""


class Answer(IntEnum):
    """Several newer presses can name the same older press. The highest answer counts."""

    APPLIES = 0
    REPLACED_WITH_NOTE = 1
    REPLACED = 2


# What each press sets. A press with no row sets nothing that another press can replace.
SETS: dict[str, tuple[str, ...]] = {
    "park": ("parking",),
    "unpark": ("parking",),
    "schedule": ("parking", "work"),
    "unschedule": ("parking",),
    "start-now": ("parking",),
    "work-on-now": ("work",),
    "add-to-queue": ("work",),
    "queue-start": ("work",),
    "queue-top": ("work",),
    "queue-bottom": ("work",),
    "queue-move": ("work",),
    "remove": ("parking", "work", "end"),
    "top": ("priority",),
    "clear-top": ("priority",),
    "add-tag": ("tag",),
    "remove-tag": ("tag",),
}
# What a newer press keeps although it does not set it all. An older press that sets this gets a note.
KEEPS: dict[str, tuple[str, ...]] = {
    "top": ("end",),
    "unschedule": ("work",),
}


def _sets(press: ListPress) -> set[tuple[str, ...]]:
    """Name each thing that the press sets, with the producer, the item or the tag that has it."""
    things = SETS.get(press["action"], ()) + (("work",) if press["starts_work"] else ())
    return {("priority", press["producer"]) if thing == "priority" else (thing, press["item"], press["tag"]) for thing in things}


def answer(newer: ListPress, older: ListPress) -> Answer:
    """Replace the older press when the newer press sets or keeps the same thing. Add a note when the newer press does not set it all."""
    new, old = _sets(newer), _sets(older)
    clears_other_item = newer["action"] == "clear-top" and newer["item"] != older["item"]
    kept = {(thing, newer["item"], newer["tag"]) for thing in KEEPS.get(newer["action"], ())}
    if not (new | kept) & old or clears_other_item:
        return Answer.APPLIES
    only_this_run = newer["scope"] == "this" and older["scope"] != "this"
    return Answer.REPLACED if old <= new and not only_this_run else Answer.REPLACED_WITH_NOTE
