"""Give each List operation one plain sentence for the report page."""
from __future__ import annotations

import re
from pathlib import PurePath
from typing import cast

from scripts.list_copy.validation_actions import (
    AnswerQuestion, BrokenWrite, FailedSend, FileQuestion, MoveUp, OldStep, Press, Refusal, RestartPages,
    RestoreFile, Together, Tool, WriteFile,
)
from scripts.list_copy.validation_list import PARTS
from scripts.production.list_records import FoundWorkAnswer

NAMED = {operation.name: operation for part in PARTS for operation in part.operations}
PART_NAMES = {part.name for part in PARTS}
VERBS = {
    "add": "Add {item} with the type {type}.",
    "answer": "Answer the question that you asked back about {item}.",
    "close": "Close {item}.",
    "deliver": "Deliver {item}.",
    "design-restart": "Start the design of {item} again after it ended early.",
    "design-take": "Start the design of {item}.",
    "fire-scheduled": "Do the timed check of the List and look at {item}.",
    "found-work": "Ask you what to do with new work that an agent found in {item}.",
    "question": "Ask you a question about {item}.",
    "question-withdraw": "Withdraw the question about {item}.",
    "queue": "Put {item} in the queue.",
    "register": "Add a picture to the design of {item}.",
    "save": "Save the Plan document of {item}.",
    "start": "Start {item}.",
    "tag": "Put a tag on {item}.",
    "take": "Take {item} from the queue.",
}
# The sentence for a value, and the sentence for no value.
FLAGS = {
    "--state": ("Give {item} the state {value}.", ""),
    "--description": ("Change the Description of {item}.", "Remove the Description of {item}."),
    "--title": ("Change the title of {item}.", ""),
    "--owner": ("Change the owner of {item}.", "Remove the owner of {item}."),
    "--clear-mark": ("Remove the mark {value} from {item}.", ""),
    "--mark": ("Put the mark {value} on {item}.", ""),
    "--blocked-by": ("Make {item} wait for {other}.", "Make {item} wait for no other item."),
    "--not-before": ("Set the earliest start time of {item}.", "Remove the earliest start time of {item}."),
    "--latest-status": ("Change the latest status of {item}.", ""),
}
NO_VALUE = ("", "none", "Not recorded")
BUTTONS = {
    "works": "Works", "not works": "Not fixed", "remove": "Close item", "read": "Mark read",
    "work-on-now": "Work on now", "add-to-queue": "Add to queue", "approve-plan": "{choice}",
    "turn-into": "Turn into {choice}", "question": "Ask question back", "feedback": "Send Feedback", "tell": "Tell",
}
CHOICES = {
    ("choose-mockup", "first"): "Mockup first", ("choose-mockup", "none"): "No mockup",
    ("answer-question", "words"): "Answer",
    **{("answer-question", answer.value): answer.label for answer in FoundWorkAnswer},
}


def _item(name: str) -> str:
    """Name the item without the name of its part."""
    return f"the item “{name.rpartition('.')[2].replace('_', ' ')}”"


def _value(arguments: tuple[str, ...], flag: str) -> str:
    """Give the word after the flag, or an empty text."""
    value = "".join(arguments[arguments.index(flag) + 1:][:1]) if flag in arguments else ""
    return "" if value.startswith("--") else value


def _changes(arguments: tuple[str, ...], item: str, flags: tuple[str, ...]) -> str:
    sentences: list[str] = []
    for flag in flags:
        if flag in arguments:
            value = _value(arguments, flag)
            if words := FLAGS[flag][value in NO_VALUE]:
                sentences.append(words.format(item=item, value=value, other=_item(value.partition(":")[0])))
                item = "it"
    return " ".join(sentences)


def _tool_words(tool: Tool, items: tuple[str, ...]) -> str:
    item = _item(items[0]) if items else "each item"
    match PurePath(tool.program).stem, tool.arguments:
        case "item_steps", (_, step, event, time, *_):
            early = " with a time in the past" if time.startswith("{at:-") else ""
            again = " This sends the same event again." if event.startswith("{run:") else ""
            return f"Record the step {step.capitalize()} for {item}{early}.{again}"
        case "staff", ("set-hold", *_):
            return ("Pause the owner of {item}." if _value(tool.arguments, "--state") == "paused"
                    else "Let the owner of {item} work again.").format(item=item)
        case _, ("update", *_):
            return _changes(tool.arguments, item, tuple(FLAGS)) or f"Change {item}."
        case _, ("queue", "--owner", *_):
            return "Read the queue of an owner."
        case _, (verb, *_):
            words = VERBS.get(verb, "").format(item=item, type=_value(tool.arguments, "--item-type"))
            return f"{words} {_changes(tool.arguments, 'it', ('--state', '--blocked-by')) if verb == 'add' else ''}".strip()
        case _:
            return ""


def _press_words(press: Press, items: tuple[str, ...]) -> str:
    found = re.findall(r'\[([\w-]+)="([^"]*)"\]', press.selector[press.selector.rfind("button["):])
    fields = dict(cast(list[tuple[str, str]], found))
    value = fields.get("value", "")
    choice = next((fields[name] for name in ("data-choice", "data-target", "data-answer") if name in fields), "")
    label = CHOICES.get((value, choice)) or BUTTONS.get(value, "").format(choice=choice)
    kind = "the Plan of " if value == "approve-plan" else ""
    return f"Press the button “{label}” for {kind}{_item(items[0]) if items else 'an item'}." if label else ""


def _file_words(path: str) -> str:
    """Name a file by its item or by its own name."""
    if path.startswith("{record:"):
        return f"the saved record of {_item(path[len('{record:'):].rstrip('}'))}"
    return "a Plan document" if path.startswith("{file:") else f"the file {PurePath(path).name}"


def must_refuse(action: object) -> bool:
    """Tell if the List must refuse the action, or one of two starts at the same moment."""
    return isinstance(action, (Refusal, Together))


def _action_words(action: object, items: tuple[str, ...]) -> str:
    """Give an empty text for an action that has no sentence."""
    extra = "The List must refuse this." if must_refuse(action) else ""
    match action:
        case AnswerQuestion():
            words = f"Answer {_item(items[0])}, which is a question from you." if items else "Answer a question from you."
        case Tool():
            words = _tool_words(action, items)
        case Press():
            words = _press_words(action, items)
        case FileQuestion():
            words = "Send a question from you in Studio." + (f" This makes {_item(items[0])}." if items else "")
        case MoveUp():
            words = f"Move {_item(items[0]) if items else 'an item'} up in the queue."
        case Together():
            words, extra = _tool_words(action.tool, items), "Do this two times at the same moment. The List must refuse one of them."
        case FailedSend():
            words, extra = _action_words(action.action, items), "No message can go out during this."
        case BrokenWrite():
            words, extra = _action_words(action.action, items), f"During this, no program can write {_file_words(action.path)}."
        case WriteFile():
            direct = "" if action.path.startswith("{file:") else ", without a List tool"
            words = f"Write {_file_words(action.path)}{direct}."
        case RestoreFile():
            words = f"Put back the old content of {_file_words(action.path)}."
        case RestartPages():
            words = "Stop the page server and start it again."
        case OldStep():
            words = f"Record the step {action.step.value.capitalize()} for {_item(action.item)} from an earlier start of its work."
        case _:
            words = ""
    return f"{words} {extra}".strip() if words else ""


def readable_name(name: str) -> str:
    return f"{name.replace('.', ' ').replace('_', ' ').capitalize()}."


def operation_sentence(name: str) -> str:
    """Say what the operation does. Without a sentence, give its name in a readable form."""
    operation = NAMED.get(name)
    return (_action_words(operation.action, operation.items) if operation else "") or readable_name(name)


def failure_sentence(name: str, *, early: bool = False) -> str:
    """Say what failed. The name can be that of a part, which can end early, or of the run of all List operations."""
    if name in PART_NAMES:
        return f"The List operations, part {name}, ended {'early' if early else 'with a fault'}."
    return f"{'Run the List operations.' if name == 'list_operations' else operation_sentence(name)} This failed."
