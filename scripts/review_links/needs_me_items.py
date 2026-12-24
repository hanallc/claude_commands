"""Render the decisions that wait on one Studio item."""
from __future__ import annotations

import html
from collections.abc import Callable
from datetime import datetime
from typing import NamedTuple

from scripts.production import list_exchange, list_records, staff, the_list
from scripts.review_links import for_you_page, item_links, page_frame, staff_names
from scripts.review_links.for_you_page import StopKind


class Approval(NamedTuple):
    ask: list_records.Ask


class Choice(NamedTuple):
    ask: list_records.Ask


class YourAnswer(NamedTuple):
    sentence: str
    opened: datetime | list_records.NoTimestamp


class MissingQuestionText(NamedTuple):
    opened: datetime | list_records.NoTimestamp


class AgentQuestion(NamedTuple):
    question: list_exchange.FiledExchange


def mark_time(item: list_records.ListItem) -> datetime | list_records.NoTimestamp:
    """Find the start of the current mark. Later edits to other marks keep that start."""
    start: datetime | list_records.NoTimestamp = list_records.NoTimestamp.UNSET
    marked = False
    for event in item.log:
        if isinstance(event.what, list_records.FieldChange) and "marks" in event.what.fields:
            active = list_records.ItemMark.NEEDS_ME in event.what.fields["marks"]
            if active and not marked:
                start = event.time
            marked = active
    return start


ANSWER = StopKind("Your answer", "answer")


type WaitingDecision = Approval | Choice | AgentQuestion | YourAnswer | MissingQuestionText


def decisions(keeper: staff.StaffId, item: list_records.ListItem,
              names: staff_names.StaffNames) -> list[WaitingDecision]:
    # Published rows omit the log and the text of approval asks.
    if item.display_only:
        try:
            item = list_records.load(keeper, item.id)
        except (OSError, ValueError):
            return [MissingQuestionText(mark_time(item))]
    waits: list[WaitingDecision] = []
    questions: set[str] = set()
    for ask in the_list.needs_me_asks(item, names.members):
        if ask.kind is list_records.AskKind.CHOICE:
            waits.append(Choice(ask))
        else:
            waits.append(Approval(ask))
    if the_list.has_open_question_to_nate(item):
        for exchange in the_list.displayed_exchanges(item):
            if (exchange.direction is list_exchange.Direction.QUESTION_TO_NATE
                    and exchange.answer is list_exchange.QuestionWithoutAnswer.OPEN):
                waits.append(AgentQuestion(exchange))
                questions.add(exchange.question.strip())
    sentence = the_list.separate_needs_me_sentence(item, names.members)
    if list_records.ItemMark.NEEDS_ME in item.marks and sentence and sentence not in questions:
        waits.append(YourAnswer(sentence, mark_time(item)))
    return waits or [MissingQuestionText(mark_time(item))]


def below_title(words: str, title: str) -> str:
    """Leave out a first line that repeats the title of the row."""
    first, _, rest = words.strip().partition("\n")
    return rest.strip() if first.strip() == title.strip() else words


def render(keeper: staff.StaffId, item: list_records.ListItem, names: staff_names.StaffNames, today: datetime, *,
           approval: Callable[[list_records.Ask], str], owner_name: Callable[[list_records.ItemOwner], str],
           text: Callable[[str], str]) -> tuple[str, str, tuple[str, ...]]:
    """Return the oldest start, the rows, and the ask that answers each row. An empty ask means an answer to the item."""
    href = page_frame.list_item_fragment(keeper, item.number, only_item=True)
    number = item_links.studio_dialog_link(href, f"#{item.number}", style=' class="list-number-reference"')
    question = item_links.studio_dialog_link(href, "Ask a question")
    rows: list[str] = []
    times: list[float] = []
    asks: list[str] = []
    for wait in decisions(keeper, item, names):
        then = "reads your answer"
        ask_key = ""
        match wait:
            case Approval(ask) | Choice(ask):
                ask_key = ask.ask_id
                opened = ask.opened
                requester = ask.target
                reason = " ".join(filter(None, (text(below_title(ask.what, item.title)), text(ask.why))))
                controls = approval(ask)
                then = "continues the work"
            case AgentQuestion(exchange):
                ask_key = exchange.source_key
                opened = exchange.asked_at
                requester = staff.StaffId(exchange.asker)
                reason = text(below_title(exchange.question, item.title))
                controls = (f'<button type="button" class="primary" data-wait-answer="{html.escape(exchange.source_key)}"'
                            + ' aria-haspopup="dialog">Answer</button>')
            case YourAnswer(sentence, opened):
                requester = item.owner
                reason = html.escape(below_title(sentence, item.title))
                controls = '<button type="button" class="primary" data-wait-answer aria-haspopup="dialog">Answer</button>'
            case MissingQuestionText(opened):
                requester = item.owner
                reason = "This item has no question text. Open it to read it."
                controls = '<button type="button" class="primary" data-wait-open aria-haspopup="dialog">Open</button>'
                then = ""
        name = owner_name(requester)
        outcome = f"{name} {then}" if then else "Not recorded"
        if isinstance(wait, Choice) and isinstance(wait.ask.details, list_records.ChoiceDetails):
            outcome = wait.ask.details.then
        moment = opened if isinstance(opened, datetime) else None
        start = "Infinity"
        if moment:
            times.append(moment.timestamp())
            start = str(times[-1])
        actions = (f'<div class="stop-controls">{controls}{question}</div>'
                   + '<p class="for-you-notice" role="alert" hidden></p>')
        body = for_you_page.stop_row(title=item.title, title_button=True, kind=ANSWER, reason=f'<p>{reason}</p>' if reason else '',
            controls=actions, number=number, requester=names.html(str(requester), name),
            waits=for_you_page.wait_value(moment, today), stops="", outcome_label="Then",
            outcome=outcome)
        asks.append(ask_key)
        rows.append(f'<article class="stop-row wait-item" data-wait-start="{start}" data-wait-ask="{html.escape(ask_key)}">{body}</article>')
    return (str(min(times)) if times else "Infinity"), ''.join(rows), tuple(asks)


STYLE = """
.list-table .list-row td[data-wait-cell]{display:none}
[data-waits-heading]:not([hidden]){padding:11px 20px;background:var(--card);border:1px solid var(--line);border-radius:12px 12px 0 0}
[data-stops-now]:not([hidden]):has(+ [data-waits-heading]:not([hidden])){margin-bottom:0;border-radius:12px 12px 0 0;border-bottom:0}
[data-stops-now]:not([hidden])+[data-waits-heading]:not([hidden]){border-radius:0}
[data-waits-heading]:not([hidden])+.list-table{border:1px solid var(--line);border-top:0;border-radius:0 0 12px 12px}
[data-waits-heading]:not([hidden])+.list-table thead{display:none}
[data-waits-heading]:not([hidden])+.list-table tbody[data-wait-start]{margin:0;border:0;border-radius:0;background:var(--card)}
[data-waits-heading]:not([hidden])+.list-table [data-wait-start]>.list-row>td{display:none}
[data-waits-heading]:not([hidden])+.list-table [data-wait-start]>.list-row>td[data-wait-cell]{
 display:table-cell;padding:0;text-align:left;border:0}
@media(min-width:961px){.list-table .list-row>td:has(+[data-wait-cell]){padding-right:20px}}
@media(max-width:960px){.list-table .list-row>td:has(+[data-wait-cell]){padding-bottom:14px}}
.list-table .list-row td[data-wait-cell]::before{content:none}
.wait-item form:has(.stop-answers){min-width:0;max-width:100%}
@media(max-width:680px){.wait-item form:has(.stop-answers){width:100%}}
.stop-row.wait-item{border-left-color:var(--warning);background:var(--card)}
.stop-answer{color:var(--warning);background:color-mix(in srgb,var(--warning) 16%,transparent)}
"""
