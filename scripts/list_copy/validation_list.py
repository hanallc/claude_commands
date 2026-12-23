"""The roles, items and ordered actions of the List validation."""
from dataclasses import dataclass

from scripts.production.list_records import OFFERED_TYPES, ItemType

PRODUCER = "validation-producer"
FIRST = "validation-east"
SECOND = "validation-west"


@dataclass(frozen=True)
class Tool:
    role: str
    arguments: tuple[str, ...]


@dataclass(frozen=True)
class Press:
    selector: str


@dataclass(frozen=True)
class Operation:
    name: str
    items: tuple[str, ...]
    action: Tool | Press


def add(kind: ItemType) -> Operation:
    name = kind.name.lower()
    owner = FIRST if kind in (ItemType.TASK, ItemType.ENHANCEMENT) else SECOND
    return Operation(f"add {name}", (name,), Tool(PRODUCER, (
        "add", "--source", "validation", "--title", f"Validate the {name} item", "--item-type", kind.value,
        "--owner", owner, "--next-step", "Read the item.", "--done-when", "The check passes.",
    )))


OPERATIONS = (
    *(add(kind) for kind in OFFERED_TYPES),
    Operation("queue enhancement", ("enhancement",), Tool(FIRST, ("queue", "enhancement"))),
    Operation("queue task", ("task",), Tool(FIRST, ("queue", "task"))),
    Operation("move task", ("task", "enhancement"), Tool(FIRST, ("move", "task", "--before", "enhancement"))),
    Operation("start task", ("task",), Tool(FIRST, ("start", "task", "--eta", "No ETA yet"))),
    Operation("deliver task", ("task",), Tool(PRODUCER, (
        "deliver", "--id", "task", "--source", "nate", "--how", "Read the result.",
        "--where", "The List page.", "--proof", "The check passed.",
    ))),
    Operation("close task", ("task",), Tool(PRODUCER, (
        "close", "--id", "task", "--source", "nate", "--words", "The result is correct.",
    ))),
)
