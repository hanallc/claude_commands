"""Give each List operation one plain sentence for the report page."""
from __future__ import annotations

from scripts.list_copy.validation_list import (
    OPERATIONS, AnswerQuestion, FileQuestion, MoveUp, Operation, Press, Refusal, Tool,
)

VERBS = {
    "add": "Add {item}.",
    "update": "Change {item}.",
    "queue": "Put {item} in the queue.",
    "start": "Start {item}.",
    "deliver": "Deliver {item}.",
    "close": "Close {item}.",
    "move": "Move {item} in the queue.",
}
# The first flag that an update has gives its sentence.
CHANGES = {
    "--clear-mark": "Remove the mark {value} from {item}.",
    "--blocked-by": "Change the items that {item} waits for.",
    "--mark": "Put the mark {value} on {item}.",
    "--owner": "Change the owner of {item}.",
    "--title": "Change the title of {item}.",
}
BUTTONS = {"not works": "Not fixed", "works": "Works", "remove": "Close", "read": "Mark read"}
NAMED = {operation.name: operation for operation in OPERATIONS}


def _tool_words(arguments: tuple[str, ...], item: str) -> str:
    verb = arguments[0] if arguments else ""
    if verb == "update":
        for flag, words in CHANGES.items():
            if flag in arguments:
                value = "".join(arguments[arguments.index(flag) + 1:][:1])
                return words.format(item=item, value=value)
    return VERBS.get(verb, "").format(item=item)


def _action_words(operation: Operation) -> str:
    """Give an empty text for an action that has no sentence."""
    item = f"the {operation.items[0].replace('_', ' ')} item" if operation.items else "an item"
    match operation.action:
        case Refusal(arguments=arguments):
            words = _tool_words(arguments, item)
            return words and f"{words} The List must refuse this."
        case AnswerQuestion():
            return "Answer the question."
        case Tool(arguments=arguments):
            return _tool_words(arguments, item)
        case FileQuestion():
            return "Ask a question."
        case MoveUp():
            return "Move an item up in the queue."
        case Press(selector=selector):
            button = next((f"the button {label}" for value, label in BUTTONS.items()
                           if f'value="{value}"' in selector), "a button")
            return f"Press {button} on the page of {item}."
        case _:
            return ""


def operation_sentence(name: str) -> str:
    """Say what the operation does. Without a sentence, give its name in a readable form."""
    operation = NAMED.get(name)
    return (_action_words(operation) if operation else "") or f"{name.replace('.', ' ').replace('_', ' ').capitalize()}."
