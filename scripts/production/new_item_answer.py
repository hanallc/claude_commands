"""Item 1021: an answer that makes a new List item names it, and the new item links back to the question.

Each staff answer command takes --new-item L<number>. It adds the line "New item: L<number>" to the answer
text, so every store and every filed copy carries the reference. The List shows that line as a link, and the
new item finds the answer that names it.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from importlib import import_module
from typing import cast

from scripts.production.staff import StaffId

NEW_ITEM_OPTION = "--new-item"
NEW_ITEM_HELP = "the List item this answer makes, as L<number>; an answer that says new item needs it"
REFUSAL = "This answer names a new item. Add --new-item L<number>."
REFERENCE_LINE = re.compile(r"^New item: L([1-9][0-9]*)[ \t]*$", re.MULTILINE)
# "New item" is also the name of a console window and its button, so those words do not count.
SAYS_NEW_ITEM = re.compile(
    r"\bnew (?:list )?item\b(?! (?:window|dialog|button|form|chip|link|command|record|row|page|box))",
    re.IGNORECASE)


def returned_words(words: str, commands: tuple[str, ...] | None = None) -> str:
    """Give the words of an answer back to the agent, with each command that can save them. None means not known."""
    if commands is None:
        return f"Your words were:\n{words}"
    use = "\n".join(("The agent that has the item answers with:", *commands)) if commands else "No question waits for this answer."
    return f"Your words were:\n{words}\n{use}"


def refused_answer(words: str, commands: tuple[str, ...] | None = None) -> str:
    """Tell that nothing was saved. Each answer command prints this after its reason."""
    return "The answer is not saved. " + returned_words(words, commands)


def other_command(key: str) -> str:
    """Say that a command cannot answer a New item, and name each command that can."""
    commands = cast(Callable[[str], tuple[str, ...]],
                    import_module("scripts.review_links.change_page").new_item_answer_commands)(key)
    if not commands:
        return "This command cannot answer a New item. No question waits for this answer."
    return "\n".join(("This command cannot answer a New item. The agent that has the item answers with:", *commands))


class AnswerNotOnList(OSError):
    """The answer is in its own record, but the write to the List failed. The same command finishes the write."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"The answer is saved, but the List does not show it yet: {reason.rstrip('.')}. "
                         + "Run the same command again. If it fails again, send this text to your showrunner.")


class NewItemRefused(ValueError):
    """The answer says that it made a new item and does not name the item."""


def numbers(text: str) -> tuple[int, ...]:
    """Give the new items that an answer names, in order."""
    if "New item: L" not in text:
        return ()
    return tuple(dict.fromkeys(int(match[1]) for match in REFERENCE_LINE.finditer(text)))


def body(text: str) -> str:
    """Give the answer without its new item lines."""
    if "New item: L" not in text:
        return text
    return REFERENCE_LINE.sub("", text).strip()


def item_number(value: str) -> int:
    match = re.fullmatch(r"[L#]?([1-9][0-9]*)", value.strip())
    if match is None:
        raise NewItemRefused(f"Use {NEW_ITEM_OPTION} L<number>, not {value!r}.")
    return int(match[1])


def answer_text(text: str, new_item: str) -> str:
    """Add the new item line, or refuse an answer that says new item and names no item."""
    if new_item:
        line = f"New item: L{item_number(new_item)}"
        return text if line in text.splitlines() else text.rstrip() + "\n\n" + line
    if not numbers(text) and SAYS_NEW_ITEM.search(text):
        raise NewItemRefused(REFUSAL)
    return text


def checked_text(text: str, new_item: str, *, keeper: StaffId | None = None) -> str:
    """Add the new item line after a check that the item exists; this is the check each answer command runs."""
    checked = answer_text(text, new_item)
    if new_item:
        # The List module imports this module and is large, so only an answer that names a new item loads it.
        require = cast(Callable[[int, StaffId | None], None],
                       import_module("scripts.production.the_list").require_new_item)
        require(item_number(new_item), keeper)
    return checked
