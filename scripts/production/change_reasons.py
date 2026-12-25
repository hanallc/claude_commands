"""Lists 2929 and 2963: why an item has no change row. The Studio and the old changes tool read the same reason."""
from __future__ import annotations

import re

from scripts.production import list_records

# Kinds that change nothing, with the words of their reason.
NO_CHANGE_KINDS = {"Question": "the item was a question", "Proposal": "the item was a proposal",
                   "Investigation": "the item was an investigation"}
CLOSED_WITH_NO_WORK = "the item closed with no work"
NONE_RECORDED = "no change was recorded"
NOT_STARTED = "the work did not start"
NOT_FINISHED = "the work is not finished"
# The full line of an item whose changes are all withdrawn.
ALL_WITHDRAWN = "Each change was withdrawn."
# Closing words of an item that closed with no work of its own.
_NO_WORK = re.compile(r"^(question closed|you approved|you read|read by|nate removed|removed by|test item)"
                      + r"|\b(duplicate of|same fault|same request|repeats list|replaced by|obsolete|withdrawn)\b",
                      re.IGNORECASE)
_NOT_STARTED_STATUS = "Not started"
_FINISHED = frozenset({list_records.ItemState.DELIVERED, list_records.ItemState.CLOSED})
_STARTED = frozenset({list_records.ItemState.WORKING, list_records.ItemState.ANSWERED})


def kind(item: list_records.ListItem) -> str:
    """The item's type, or the type of its report when the item has none."""
    found = item.item_type
    if found is list_records.NoItemType.ABSENT and isinstance(report := list_records.ask_report(item), list_records.ListReport):
        found = list_records.TYPE_BY_REPORT[report.kind]
    return str(found.value)


def no_work(item: list_records.ListItem) -> str:
    """Why a finished item has no change of its own, or empty when it has one."""
    if (reason := NO_CHANGE_KINDS.get(kind(item))) is not None:
        return reason
    if _NO_WORK.search(" ".join(item.closing_words.split())):
        return CLOSED_WITH_NO_WORK
    # A Closed item whose last status says the work never started has no change (List 2929, item 2992).
    if item.state is list_records.ItemState.CLOSED and item.latest_status.startswith(_NOT_STARTED_STATUS):
        return CLOSED_WITH_NO_WORK
    return ""


def empty_line(item: list_records.ListItem) -> str:
    """The one line of an item with no change row: 'No change: …' when it is finished, else 'No changes yet: …'."""
    if item.state in _FINISHED:
        return f"No change: {no_work(item) or NONE_RECORDED}"
    return f"No changes yet: {NOT_FINISHED if item.state in _STARTED else NOT_STARTED}"
