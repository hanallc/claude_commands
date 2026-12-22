"""Render the decisions that wait on one Studio item."""
from __future__ import annotations

import html
from collections.abc import Callable
from datetime import datetime
from typing import NamedTuple

from scripts.production import list_records, staff, the_list
from scripts.review_links import for_you, for_you_page, item_links, page_frame, staff_names
from scripts.review_links.for_you_page import StopKind


# Temporary shared row until l5907rows supplies these names in for_you_page.
class RowFact(NamedTuple):
    label: str
    value: str
    tone: str = ""


class WideRow(NamedTuple):
    title: str
    kind: StopKind
    reason: str
    controls: str
    facts: tuple[RowFact, ...]


def wide_row(row: WideRow) -> str:
    facts = ''.join(f'<dt>{html.escape(f.label)}</dt><dd class="{f.tone}">{f.value}</dd>' for f in row.facts)
    return ('<div class="stop-main"><div class="stop-heading">'
            + f'<h2>{row.title}</h2><span class="stop-pill stop-{row.kind.tone}">{html.escape(row.kind.label)}</span></div>'
            + row.reason + row.controls + '</div><dl class="stop-facts">' + facts + '</dl>')


WIDE_ROW_STYLE = """
.wait-item .stop-heading{display:flex;align-items:start;justify-content:space-between;gap:12px;flex-wrap:wrap}
.wait-item h2{flex:1 1 10em;min-width:0;font-size:17px;line-height:24px;margin:0;color:var(--ink)}
.wait-item .stop-pill{border-radius:6px;padding:2px 9px;font:inherit;font-size:12px;line-height:19px;font-weight:700}
.wait-item .stop-facts{display:grid;grid-template-columns:72px minmax(0,1fr);gap:5px 12px;margin:2px 0 0;
 font-size:14px;line-height:20px;align-content:start}
.wait-item dt{color:var(--ink-3)}.wait-item dd{margin:0;color:var(--ink-2)}
"""
# End temporary shared row.


class Approval(NamedTuple):
    ask: list_records.Ask


class YourAnswer(NamedTuple):
    sentence: str
    opened: datetime


def mark_time(item: list_records.ListItem, today: datetime) -> datetime:
    """Find the start of the current mark. Later edits to other marks keep that start."""
    start = item.opened if isinstance(item.opened, datetime) else today
    marked = False
    for event in item.log:
        if isinstance(event.what, list_records.FieldChange) and "marks" in event.what.fields:
            active = list_records.ItemMark.NEEDS_ME in event.what.fields["marks"]
            if active and not marked:
                start = event.time
            marked = active
    return start


ANSWER = StopKind("Your answer", "answer")


type WaitingDecision = Approval | YourAnswer


def decisions(keeper: staff.StaffId, item: list_records.ListItem, names: staff_names.StaffNames,
              today: datetime) -> list[WaitingDecision]:
    # Published rows omit the log and the text of approval asks.
    if item.display_only:
        try:
            item = list_records.load(keeper, item.id)
        except (OSError, ValueError):
            # Keep the ordinary row if the record changed during publication.
            return []
    waits: list[WaitingDecision] = [Approval(ask) for ask in the_list.needs_me_asks(item, names.members)]
    if list_records.ItemMark.NEEDS_ME in item.marks and item.needs_me_sentence:
        waits.append(YourAnswer(item.needs_me_sentence, mark_time(item, today)))
    return waits


def render(keeper: staff.StaffId, item: list_records.ListItem, names: staff_names.StaffNames, today: datetime, *,
           approval: Callable[[list_records.Ask], str], owner_name: Callable[[list_records.ItemOwner], str],
           text: Callable[[str], str]) -> tuple[str, str]:
    href = page_frame.list_item_fragment(keeper, item.number, only_item=True)
    number = item_links.studio_dialog_link(href, f"#{item.number}")
    question = item_links.studio_dialog_link(href, "Ask a question")
    title = '<button type="button" data-wait-title>' + html.escape(item.title) + '</button>'
    rows: list[str] = []
    times: list[float] = []
    for wait in decisions(keeper, item, names, today):
        match wait:
            case Approval(ask):
                opened = ask.opened
                requester = ask.target
                reason = text(ask.what) + " " + text(ask.why)
                controls = approval(ask)
                then = "continues the work"
            case YourAnswer(sentence, opened):
                requester = item.owner
                reason = html.escape(sentence)
                controls = '<button type="button" data-wait-answer aria-haspopup="dialog">Answer</button>'
                then = "reads your answer"
        name = owner_name(requester)
        age = for_you_page.waits_text(opened, today).removeprefix("waits ")
        tone = "old" if today - opened >= for_you.OLD_REQUEST_AGE else ""
        facts = (RowFact("Item", number), RowFact("Asked by", names.html(str(requester), name)),
                 RowFact("Waits", age, tone), RowFact("Then", f"{html.escape(name)} {then}"))
        actions = f'<div class="wait-actions">{controls}{question}</div><p role="alert" hidden></p>'
        body = wide_row(WideRow(title, ANSWER, f'<p class="wait-reason">{reason}</p>', actions, facts))
        times.append(opened.timestamp())
        rows.append(f'<article class="wait-item" data-wait-start="{opened.timestamp()}">{body}</article>')
    return (str(min(times)), ''.join(rows)) if rows else ('', '')


STYLE = WIDE_ROW_STYLE + """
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
.wait-item{--gold:var(--warning);display:grid;grid-template-columns:minmax(0,1fr) min(30%,300px);
 gap:32px;padding:18px 20px 18px 18px;border-left:4px solid var(--gold);border-bottom:1px solid var(--line);
 color:var(--ink);overflow-wrap:anywhere}
.wait-item .stop-answer,.wait-item .old{color:var(--gold)}
.wait-item .stop-answer{background:color-mix(in srgb,var(--gold) 16%,transparent)}
.wait-item [data-wait-title]{background:none;padding:0;border:0;color:inherit;text-align:left;font:inherit;overflow-wrap:anywhere;min-height:0;height:auto;display:block;white-space:normal;max-width:100%}
.wait-item .wait-reason{margin:7px 0 0;font-size:15px;line-height:22px;color:var(--ink-2)}
.wait-item .wait-actions{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-top:14px}
.wait-actions form{margin:0;display:flex;gap:10px;flex-wrap:wrap}
.wait-actions button{border:1px solid transparent;border-radius:8px;padding:7px 16px;background:var(--accent);
 color:#fff;font:inherit;font-size:14px;min-height:44px}
.wait-actions a{font-size:15px;font-weight:400;padding:10px 6px;text-underline-offset:3px}
.wait-item :is(button,a):focus-visible{outline:2px solid var(--accent);outline-offset:3px}
.wait-item [role=alert]{color:var(--error)}
@media(max-width:680px){.wait-item{grid-template-columns:minmax(0,1fr);gap:14px;padding:16px}}
"""
