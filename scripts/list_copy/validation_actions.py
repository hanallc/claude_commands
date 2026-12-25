"""The action types of the List validation, and the helpers that write its operations.

A word that is exactly an item name or a role name becomes its identity. Text can also hold these placeholders:
`{item:name}`, `{number:name}`, `{role:name}`, `{record:name}`, `{file:word}`, `{at:+3h}`, `{run}` and `{run:operation}`.
Write a real brace two times.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

from scripts.list_copy.validation_result import NotBuilt
from scripts.production.list_records import ItemType, WorkStep

PRODUCER = "validation-producer"
# The owner of the scheduled jobs of the box.
KEEPER = "keeper"
LIST_PROGRAM = "scripts/production/the_list.py"


@dataclass(frozen=True)
class Tool:
    """Run one program of the copy as a role. Name `program` by keyword; it is a path in the code of the copy."""
    role: str
    arguments: tuple[str, ...]
    program: str = field(default=LIST_PROGRAM, kw_only=True)


@dataclass(frozen=True)
class Refusal(Tool):
    """The tool must refuse with exactly this text: the error text, or the words that it prints when it ends with 0."""
    reason: str


@dataclass(frozen=True)
class FileQuestion:
    recipient: str
    words: str


@dataclass(frozen=True)
class AnswerQuestion(Tool):
    """Use the reply command that Studio sent to the recipient."""


@dataclass(frozen=True)
class MoveUp:
    owner: str


@dataclass(frozen=True)
class Click:
    selector: str


@dataclass(frozen=True)
class Type:
    selector: str
    words: str


@dataclass(frozen=True)
class Press:
    """Do the page steps, then press the last control.

    `page` is the page that holds the control: an address that starts with "/", or a fragment of Studio.
    The selectors then count from the document.
    Without it, the page is that of the first item, and the selectors count from the item.
    `sends` tells that the page server sends a message that no saved notice of the item shows.
    The operation then waits for a send in the outbox, and fails without one.
    """
    selector: str
    before: tuple[Click | Type, ...] = ()
    page: str = ""
    sends: bool = False


@dataclass(frozen=True)
class Together:
    """Start the same tool two times at one time. Exactly one start does the work. The other start gives the refusal.

    The word `{run}` is a different run ID in each start. In the reason it is the run that won.
    """
    tool: Refusal


@dataclass(frozen=True)
class FailedSend:
    """Run the tool while each send fails. Then let the sends succeed again. The tool must try to send.

    `error` holds the exact error lines about the items of the run when the tool ends with 0. Empty: it prints none.
    """
    action: Tool
    error: str = ""


@dataclass(frozen=True)
class BrokenWrite:
    """Run the action while the file at `path` cannot be written. The action must fail. A file that exists stays readable.

    The obstacle goes away after the action. A press then waits for the result of the page action.
    """
    action: Tool | Press
    path: str


@dataclass(frozen=True)
class WriteFile:
    """Write a plan document, a picture, or a saved record that no tool makes. Bytes hold no placeholder."""
    path: str
    content: str | bytes


@dataclass(frozen=True)
class RestoreFile:
    """Put back the content that WriteFile replaced."""
    path: str


@dataclass(frozen=True)
class RestartPages:
    """Stop the page server and start it again."""


@dataclass(frozen=True)
class OldStep:
    """Give the List a step event that names this Working count of the item. `started` can hold a placeholder."""
    item: str
    step: WorkStep
    started: str
    working_count: int


type Action = (Tool | FileQuestion | MoveUp | Press | Together | FailedSend | BrokenWrite | WriteFile | RestoreFile
               | RestartPages | OldStep | NotBuilt)


@dataclass(frozen=True)
class Operation:
    """One step of the validation. It can have no item. An `add` makes its first item.

    `makes` names each other new item by number order.
    """
    name: str
    items: tuple[str, ...]
    action: Action
    makes: tuple[str, ...] = ()
    # Each operation is one hour after the last one. This is the extra time.
    later: timedelta = timedelta(0)
    # The driver writes these files before the action.
    files: tuple[WriteFile, ...] = ()


@dataclass(frozen=True)
class Part:
    """Operations that use only their own items and their own test units. The producer is common."""
    name: str
    roles: tuple[str, ...]
    operations: tuple[Operation, ...]


def add(row: str, kind: ItemType, owner: str, *fields: str, item: str = "") -> Operation:
    """Add an item. Without a name, the item has the name of its type."""
    name = item or kind.name.lower()
    return Operation(row, (name,), Tool(PRODUCER, (
        "add", "--source", "validation", "--title", f"Validate the {name} item", "--item-type", kind.value,
        "--owner", owner, "--next-step", "Read the item.", "--done-when", "The check passes.", *fields,
    )))


def update(row: str, item: str, *fields: str) -> Operation:
    return Operation(row, (item,), Tool(PRODUCER, ("update", "--id", item, *fields)))


def after(row: str, item: str, predecessor: str, *fields: str) -> Operation:
    return Operation(row, (item, predecessor), Tool(PRODUCER, (
        "update", "--id", item, "--blocked-by", f"{predecessor}:Delivered", *fields,
    )))


def start(row: str, item: str, owner: str) -> Operation:
    return Operation(row, (item,), Tool(owner, ("start", item, "--eta", "No ETA yet")))


def deliver(row: str, item: str, proof: str = "The check passed.") -> Operation:
    return Operation(row, (item,), Tool(PRODUCER, (
        "deliver", "--id", item, "--source", "nate", "--how", "Read the result.",
        "--where", "The List page.", "--proof", proof,
    )))


def close(row: str, item: str) -> Operation:
    return Operation(row, (item,), Tool(PRODUCER, (
        "close", "--id", item, "--source", "nate", "--words", "The result is correct.",
    )))


def press(button: str, item: str, value: str) -> Operation:
    return Operation(f"buttons.{button}", (item,), Press(f'button[name="action"][value="{value}"]'))


def turn_into(row: str, item: str, target: ItemType) -> Operation:
    """Open the menu of the item and press the type. A Task asks for one more choice."""
    menu = Click("[data-work-item-toggle]")
    before = (menu, Click("[data-task-choice]")) if target is ItemType.TASK else (menu,)
    return Operation(row, (item,), Press(
        f'button[name="action"][value="turn-into"][data-target="{target.value}"]', before=before))
