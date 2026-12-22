"""Render the open actions that need the user."""
from __future__ import annotations

import hashlib
import html
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, tzinfo
from pathlib import Path
from typing import NamedTuple

from scripts.for_you.action import REVIEW_PATH, ActionListItem
from scripts.lib import conf
from scripts.lib.user_zone import user_zone
from scripts.production import refused_actions, staff, the_list, update_registration
from scripts.review_links import change_browser, change_page, for_you, go_ledger, item_links, page_frame, staff_names
from scripts.review_links.for_you_rows import ActionRequesterName, ForYouRow, Requesters, machine_location
from scripts.review_links.refusal_answer_index import RefusalAnswerFailed, RefusalAnswerSending

PAGE_PATH = "/console/for-you.html"
CLEAR_PATH = "/console/for-you-clear"
# This address holds the rows for the Studio script. A window that opens it shows the Studio Needs me list, which has their
# style and controls. The Studio script parses the page and runs no script in it.
OPEN_NEEDS_ME = ('<script>document.documentElement.hidden=true;location.replace("' + page_frame.STUDIO_PAGE_PATH
                 + '#show=needs-me");</script>')
READ_ERROR = "Some actions could not be read."
PARTIAL_READ = "At least one record could not be read."
REFUSAL_HEADING = re.compile(r"(?m)^(Why the unit ran the command|Answers)$")


def requester_fields(row: ForYouRow, names: staff_names.StaffNames,
                     targets: Mapping[int, item_links.ItemLinkTarget]) -> list[tuple[str, str]]:
    """Render the requester roles and the link to the action's List item."""
    fields = [('Requester', html.escape(member)) if isinstance(member, str)
              else (member.kind.capitalize(), names.html(member.id, member.name)) for member in row.requester_chain]
    if not fields:
        fields.append(('Requester', html.escape(row.requested_by or 'Not recorded')))
    if isinstance(row.item, ActionListItem):
        label = f'#{row.item.number}'
        target = row.question_target or targets.get(row.item.number)
        if target is not None:
            href = page_frame.STUDIO_PAGE_PATH + target.fragment(only_item=True)
            label = item_links.studio_dialog_link(href, label, style=' class="list-number-reference"', review_overlay=True)
        fields.append(('Item', label))
    return fields


def _item_targets(rows: tuple[ForYouRow, ...],
                  members: staff.StaffSnapshot) -> Mapping[int, item_links.ItemLinkTarget]:
    """Read only the List items that the open actions name."""
    numbers = {row.item.number for row in rows if isinstance(row.item, ActionListItem) and row.question_target is None}
    numbers.update(number for row in rows if row.key.startswith("question/")
                   for number in item_links.reference_numbers(_refusal_body(row.reason)))
    identities = frozenset(f"L{number}" for number in numbers)
    if not identities:
        return item_links.NO_ITEM_TARGETS
    aliases: dict[Path, list[staff.StaffId]] = {}
    items = the_list.display_list_records(include_closed=True, only_items=identities, aliases=aliases)
    return item_links.item_link_targets(items, members, folder_aliases=aliases)


def question_link(row: ForYouRow, *, label: str = '', control: str = '') -> str:
    if not row.question_href and row.key.startswith("question/"):
        minutes = refused_actions.retry_minutes()
        off = "The retry is off." if minutes is refused_actions.RetryState.OFF else ""
        reason = html.escape(row.studio_filing_error or "")
        if row.filing_failures >= refused_actions.filing_failure_limit():
            state = " " + off if off else ""
            detail = f" {reason}" if reason else ""
            return ('<p role="status">This question cannot be filed in Studio. '
                    f'Ask the showrunner to check the refusal scan, or close this item.{detail}{state}</p>')
        retry = off or ("It is tried again each minute." if minutes == 1 else
                 f"It is tried again every {minutes} minutes." if isinstance(minutes, int) else
                 "Ask the showrunner to check the refusal scan.")
        status = f"Studio could not add this question. {reason}" if reason else "This question is not ready to answer yet."
        return f'<p role="status">{status} {retry}</p>'
    target = row.question_target
    if target is None:
        return '<p role="status">The Studio item is unavailable.</p>'
    href = target.studio_url(only_item=True)
    label = label or ("Open Go ask" if row.key.startswith("list-go/") else "Open question")
    style = f' class="refusal-link" data-refusal-control="{control}"' if control else ''
    return item_links.studio_dialog_link(href, label, style=style, review_overlay=True)


def _refusal_body(text: str) -> str:
    """Render the stored command with the shared question renderer and code block."""
    def prose(part: str) -> str:
        return change_browser.paragraph_text_html(REFUSAL_HEADING.sub(r"### \1", part))

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    content: list[str] = []
    # A card saved before the refusal card fields keeps its command in the same closed detail.
    if (refused := update_registration.refused_command_text(text, refusal=True)) is not None:
        if refused.before.strip():
            content.append(page_frame.render_code_blocks(refused.before, prose))
        content.append(page_frame.refused_command_detail(refused.command, tool=refused.tool))
        text = refused.after
    if text.strip():
        content.append(page_frame.render_code_blocks(text, prose))
    return '<div class="for-you-question">' + "".join(content) + '</div>'


class RefusalParts(NamedTuple):
    """Hold the three parts of a refusal card, so a Needs me row can place them in its own cells."""

    introduction: str
    answers: str
    footer: str


def refusal_parts(title: str, refusal: update_registration.RefusalCard, *, tools: str = '',
                  receiver: page_frame.SendReceiver | None = None, answerable: bool = False,
                  targets: Mapping[int, item_links.ItemLinkTarget] = item_links.NO_ITEM_TARGETS,
                  link_location: item_links.ItemLinkLocation = item_links.ItemLinkLocation.REVIEW_DIALOG) -> RefusalParts:
    """Render the title and context, the answer buttons, and the command detail of one refusal."""
    def link_prose(markup: str) -> str:
        return item_links.link_html(markup, targets.get, link_location) if targets else markup

    choices: list[str] = []
    for index, answer in enumerate(refusal.answers):
        style = ' class="primary"' if index == 0 else ''
        choice = f' data-refusal-answer="{html.escape(answer.label, quote=True)}"'
        if receiver is not None:
            control = page_frame.send_button(answer.label, receiver, f'name="outcome" value="answer"{style}{choice}')
        else:
            disabled = '' if answerable else ' disabled'
            control = f'<button type="button"{style}{choice}{disabled}>{html.escape(answer.label)}</button>'
        effect = link_prose(change_page.inline_html(answer.effect))
        choices.append(f'<div>{control}<p>{effect}</p></div>')
    note = update_registration.refusal_command_cut_note(refusal.omitted)
    cut = f'<p class="refusal-cut">{html.escape(note)}</p>' if note else ''
    introduction = link_prose('<h2>' + html.escape(title) + '</h2>'
                              + '<div class="refusal-context"><p>' + change_page.inline_html(refusal.context)
                              + '</p></div>')
    # The permission check reason is raw check text, so it stays in the closed detail with the command.
    detail = page_frame.refused_command_detail(refusal.command, tool=refusal.tool,
                                               reason=change_page.inline_html(refusal.reason))
    return RefusalParts(introduction, '<div class="refusal-answers">' + ''.join(choices) + '</div>',
                        '<div class="refusal-footer">' + detail + cut + tools + '</div>')


def refusal_content(title: str, refusal: update_registration.RefusalCard, *, tools: str = '',
                    receiver: page_frame.SendReceiver | None = None, answerable: bool = False,
                    targets: Mapping[int, item_links.ItemLinkTarget] = item_links.NO_ITEM_TARGETS,
                    link_location: item_links.ItemLinkLocation = item_links.ItemLinkLocation.REVIEW_DIALOG) -> str:
    """Render the shared refusal card in Review."""
    parts = refusal_parts(title, refusal, tools=tools, receiver=receiver, answerable=answerable, targets=targets,
                          link_location=link_location)
    return '<div class="refusal-card">' + ''.join(parts) + '</div>'


def waits_text(opened: datetime, today: datetime) -> str:
    """Say how long a request waits: minutes, then hours, then days."""
    minutes = max(0, int((today - opened).total_seconds() // 60))
    if minutes < 60:
        return f"waits {minutes} min"
    hours = minutes // 60
    return f"waits {hours} h" if hours < 48 else f"waits {hours // 24} days"


class StopKind(NamedTuple):
    """Name one kind of row that stops work, with the tone of its pill."""

    label: str
    tone: str


GO_KIND = StopKind("Waiting for your Go", "go")
REFUSED_KIND = StopKind("Refused action", "refused")
COMMAND_KIND = StopKind("Command for you", "command")
REBUILD_KIND = StopKind("Rebuild", "rebuild")
NO_ITEM = '<span class="stop-no-item" aria-label="No List item">—</span>'


def stop_kind(row: ForYouRow) -> StopKind:
    if row.key.startswith("list-go/"):
        return GO_KIND
    if row.refusal is not None or row.key.startswith("question/"):
        return REFUSED_KIND
    return REBUILD_KIND if row.kind == "rebuild" else COMMAND_KIND


class StopSenders(NamedTuple):
    """Show the sender of a row: its owner, its producer and the whole chain (List 2403)."""

    owner: str
    producer: str
    chain: str


def stop_senders(chain: tuple[ActionRequesterName | str, ...], names: staff_names.StaffNames, *,
                 no_item: bool = False) -> StopSenders:
    parts = [html.escape(member) if isinstance(member, str)
             else f'{html.escape(member.kind.capitalize())} {names.html(member.id, member.name)}' for member in chain]
    if no_item:
        parts.append('no List item')
    owner = next(iter(chain), "")
    producer = next((member for member in chain if not isinstance(member, str) and member.kind == "producer"), None)
    return StopSenders(html.escape(owner) if isinstance(owner, str) else names.html(owner.id, owner.name),
                       names.html(producer.id, producer.name) if producer is not None else '',
                       '<p class="stop-chain">' + ' · '.join(parts) + '</p>')


def stop_state(kind: StopKind, stops: str, moment: datetime | None, today: datetime) -> str:
    """Show the kind, what stops until nate acts, and how long the row waits."""
    old = ' old-request' if moment is not None and today - moment >= for_you.OLD_REQUEST_AGE else ''
    waits = f'<span class="stop-waits{old}">{waits_text(moment, today)}</span>' if moment is not None else ''
    stops_line = f'<span class="stop-stops">Stops: {html.escape(stops)}</span>' if stops and stops != "Not recorded" else ''
    return f'<span class="stop-pill stop-{kind.tone}">{html.escape(kind.label)}</span>' + stops_line + waits


def stop_row(attributes: str, *, number: str, senders: StopSenders, item: str, state: str, next_step: str,
             moment: datetime | None) -> str:
    """Lay out one row that stops work in the six Studio columns."""
    order = f' data-stop-at="{moment.timestamp()}"' if moment is not None else ''
    return (f'<article class="stop-row"{attributes}{order}>'
            + f'<div class="stop-number">{number}</div><div class="stop-owner">{senders.owner}</div>'
            + f'<div class="stop-producer">{senders.producer}</div><div class="stop-item">{item}</div>'
            + f'<div class="stop-state">{state}</div><div class="stop-next">{next_step}</div></article>')


def _number(row: ForYouRow, targets: Mapping[int, item_links.ItemLinkTarget]) -> str:
    if not isinstance(row.item, ActionListItem):
        return NO_ITEM
    label = str(row.item.number)
    target = row.question_target or targets.get(row.item.number)
    if target is None:
        return label
    href = page_frame.STUDIO_PAGE_PATH + target.fragment(only_item=True)
    return item_links.studio_dialog_link(href, label, style=' class="list-number-reference"', review_overlay=True)


class GoRow(NamedTuple):
    """Hold one open Go request as a Needs me row: its shared row and the signed fields of its Go and No forms."""

    row: ForYouRow
    fields: str


def go_controls(row: ForYouRow, fields: str) -> str:
    """Show the Go and No buttons of one Go request, and the link to ask about it in its item."""
    return (f'<div class="stop-go-controls"><form method="post" action="{go_ledger.GO_PATH}" data-go-box-form="go">{fields}'
            + '<button type="submit" class="primary">Go</button></form>'
            + f'<form method="post" action="{go_ledger.GO_NO_PATH}" data-go-box-form="no">{fields}'
            + '<button type="submit" class="stop-refuse">No</button></form>'
            + question_link(row, label="Ask a question") + '</div>')


def card(row: ForYouRow, *,
         names: staff_names.StaffNames | staff_names.NameReading = staff_names.NameReading.CURRENT,
         targets: Mapping[int, item_links.ItemLinkTarget] = item_links.NO_ITEM_TARGETS,
         requesters: Requesters | None = None, zone: tzinfo | None = None, today: datetime | None = None,
         go_fields: str = "") -> str:
    """Show one thing that stops work as a Needs me row: sender, item, kind, what stops, and its controls."""
    close_id = row.refusal_close_id
    card_id = close_id or row.clear_id
    clear_attr, close = "", ""
    if close_id:
        clear_attr = f' data-clear-id="{html.escape(close_id, quote=True)}"'
        close = ('<button type="button" class="button-outline" data-for-you-clear data-for-you-close>Close item</button>')
    names = staff_names.for_page(names, staff.StaffSnapshot(()))
    if not row.requester_chain:
        row = replace(row, requesters=requesters or Requesters(names.members))
    zone = zone or user_zone()
    moment = row.request_time(zone)
    today = today or datetime.now(zone)
    delivery_attr = ''
    delivery_status = ''
    delivery = row.refusal_delivery
    if isinstance(delivery, (RefusalAnswerSending, RefusalAnswerFailed)):
        # A row with a sending answer stays hidden. A failed delivery shows on the row.
        state = "failed" if isinstance(delivery, RefusalAnswerFailed) else "sending"
        delivery_attr = f' data-refusal-delivery="{state}"'
        if isinstance(delivery, RefusalAnswerFailed):
            reference = html.escape(delivery.reference, quote=True)
            delivery_status = (f'<p data-refusal-status data-refusal-failure="{reference}" role="status">'
                               'Answer saved. Delivery failed.</p>')
        else:
            delivery_status = '<p data-refusal-status role="status">Sending answer.</p>'
    senders = stop_senders(row.requester_chain, names, no_item=not isinstance(row.item, ActionListItem))
    title = f'<h2>{html.escape(row.title)}</h2>' + senders.chain
    if row.refusal is not None:
        if row.question_href:
            tools = ('<div class="refusal-tools">' + question_link(row, label='Ask question', control='ask')
                     + question_link(row, label='Later', control='later') + close + '</div>')
            status = '<p data-refusal-status role="status" hidden></p>'
        else:
            tools, status = ('<div class="refusal-tools">' + close + '</div>' if close else ''), delivery_status or question_link(row)
        parts = refusal_parts(row.title, row.refusal, tools=tools, answerable=bool(row.question_href), targets=targets)
        context = parts.introduction.split('</h2>', 1)[1]
        item = title + context
        next_step = '<div class="refusal-card">' + parts.answers + parts.footer + status + '</div>'
    elif go_fields:
        item = title + (f'<p>{html.escape(row.reason)}</p>' if row.reason else '')
        next_step = go_controls(row, go_fields)
    elif row.is_question_card:
        item = title + item_links.link_html(_refusal_body(row.reason), targets.get, item_links.ItemLinkLocation.REVIEW_DIALOG)
        next_step = (delivery_status or question_link(row)) + close
    else:
        if (decision := row.decision) is not None:
            sentences = (("You approve:", decision.approves), ("After you say go:", decision.after_go),
                         ("If you do nothing:", decision.if_nothing))
            details = '<div class="for-you-facts">' + "".join(
                f'<p><strong>{label}</strong> {html.escape(sentence)}</p>' for label, sentence in sentences) + '</div>'
        else:
            reasons = dict.fromkeys(request.reason for request in row.requests if request.reason)
            reason = "\n".join(reasons) or row.reason
            details = f'<p>{html.escape(reason)}</p>' if reason else ''
        item = title + details
        where = (f"Type this in the {row.tab} tab." if row.tab else row.card_kind.direction
                 or ("Run " + machine_location(row.machine) + (f" in {row.cwd}." if row.cwd else ".")))
        close_line = html.escape(row.card_kind.close_line(row.machine))
        next_step = (f'<div class="for-you-close"><span>{close_line}</span>'
                     + '<button type="button" class="button-outline" data-for-you-clear>Clear</button></div>'
                     + f'<p class="for-you-instruction">{html.escape(where)}</p>' + page_frame.copy_code_block(row.command))
        clear_attr = f' data-clear-id="{html.escape(row.clear_id, quote=True)}"'
    state = stop_state(stop_kind(row), row.waits, moment, today)
    focus_attr = (f' data-list-item-focus="{html.escape(row.key, quote=True)}" tabindex="-1"'
                  if row.refusal is not None or row.is_question_card or isinstance(row.item, ActionListItem) else "")
    style = ' data-stop-refusal' if row.refusal is not None else ''
    # The question has its own List row, so the Studio counts the two rows once.
    if (question := row.question_target) is not None:
        style += f' data-list-key="{html.escape(f"{question.keeper}/L{question.number}", quote=True)}"'
    content = item + state + next_step
    revision = hashlib.sha256((card_id + "\0" + content).encode()).hexdigest()
    attributes = (f' data-action="{html.escape(row.key, quote=True)}"' + style + clear_attr + focus_attr + delivery_attr
                  + f' data-card-revision="{revision}"')
    return stop_row(attributes, number=_number(row, targets), senders=senders, item=item, state=state,
                    next_step=next_step, moment=moment)


def render(*, clear_token: str = "", delivery_status: change_page.DeliveryStatus | None = None,
           go_rows: Sequence[GoRow] = ()) -> bytes:
    """Render the rows that stop work now. The Studio Needs me list reads them from this page."""
    started, read_at = time.perf_counter(), time.time()
    snapshot = for_you.read_for_console(include_running_revision=True, delivery_status=delivery_status)
    return _render(snapshot, started, read_at, clear_token, go_rows)


def unavailable() -> bytes:
    """Answer with no count, so the Studio shows that the rows could not be read."""
    started, read_at = time.perf_counter(), time.time()
    return _render(None, started, read_at)


def _render(snapshot: for_you.ForYouSnapshot | None, started: float, read_at: float, clear_token: str = "",
            go_rows: Sequence[GoRow] = ()) -> bytes:
    count_attr, cards, known = "", "", False
    show_partial = False
    sources = dict.fromkeys(source.source for source in snapshot.unavailable) if snapshot is not None else {}
    if snapshot is not None:
        if isinstance(count := snapshot.count_with_current_stores(allow_partial=True), for_you.KnownOpenCount):
            known = True
            count_attr = f' data-count="{count.value + len(go_rows)}"'
            open_count = snapshot.open_count
            if isinstance(open_count, for_you.PartialOpenCount):
                show_partial = open_count.affected_parts != (for_you.ForYouCountPart.REBUILD_COMPARISON,)
            if (not isinstance(open_count, for_you.PartialOpenCount)
                    or for_you.ForYouCountPart.REFUSAL_QUESTIONS not in open_count.affected_parts):
                count_attr += ' data-refusal-read-complete'
        # An unknown count can include saved rebuild rows that are done, so the rebuild rows hide then.
        go_fields = {go.row.key: go.fields for go in go_rows}
        open_rows = snapshot.open_rows if known else tuple(row for row in snapshot.open_rows if row.kind != "rebuild")
        rows = open_rows + tuple(go.row for go in go_rows)
        try:
            names = staff_names.StaffNames(snapshot.members)
        except (OSError, conf.Unusable):
            names = staff_names.StaffNames(snapshot.members, read_colors=False)
        targets = _item_targets(rows, snapshot.members)
        if rows:
            requesters = Requesters(names.members)
            zone = user_zone()
            today = datetime.now(zone)
            # The oldest request comes first. A row with no request time comes last.
            ordered = sorted(rows, key=lambda row: _order(row, zone))
            cards = ''.join(card(row, names=names, targets=targets, requesters=requesters, zone=zone, today=today,
                                 go_fields=go_fields.get(row.key, "")) for row in ordered)
    source_notice = f"Unavailable sources · {', '.join(sources)}." if sources else ""
    body = (OPEN_NEEDS_ME + f'<div data-for-you-cards data-clear-token="{html.escape(clear_token, quote=True)}"{count_attr}>'
            + f'<p data-for-you-partial{"" if show_partial else " hidden"}>{PARTIAL_READ}</p>'
            + f'<p data-for-you-sources{"" if source_notice else " hidden"}>{html.escape(source_notice)}</p>'
            + cards + '</div>')
    return page_frame.complete_detail(page_frame.rendered(change_page.document(body, "For you"), started, read_at))


def stops_section() -> str:
    """Place the empty group of rows that stop work now. The Studio script reads the rows from PAGE_PATH."""
    return (f'<section class="stops-now" data-stops-now data-stops-path="{PAGE_PATH}" data-clear-path="{CLEAR_PATH}" '
            + f'data-review-path="{REVIEW_PATH}" aria-labelledby="stops-now-heading" hidden>'
            + '<h2 class="stops-group" id="stops-now-heading">Stops work now · <span data-stops-count>0</span> · oldest first</h2>'
            + '<p class="for-you-notice" data-for-you-notice role="alert" hidden></p>'
            + '<p data-for-you-answer-sent role="status" hidden>Answer sent.</p>'
            + '<div data-for-you-unavailable hidden>'
            + f'<p data-for-you-read-error role="status">{READ_ERROR}</p>'
            + f'<p data-for-you-partial role="status" hidden>{PARTIAL_READ}</p>'
            + '<p data-for-you-sources role="status" hidden></p>'
            + '<button type="button" class="button-outline" data-for-you-retry>Retry</button></div>'
            + '<div data-for-you-cards></div></section>')


def _order(row: ForYouRow, zone: tzinfo) -> tuple[bool, float]:
    moment = row.request_time(zone)
    return (moment is None, moment.timestamp() if moment is not None else 0.0)


REFUSAL_STYLE = '''
.refusal-card{min-width:0;container-type:inline-size;font:15px/1.45 system-ui,sans-serif;color:var(--ink)}
.refusal-card h2{margin:0 0 12px;font-size:18px;line-height:1.3}
.refusal-card p{margin:0;color:var(--ink-2);overflow-wrap:anywhere}
.refusal-context p{max-width:62ch}
.refusal-context p+p{margin-top:8px}
.refusal-answers{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;margin-block:24px}
.refusal-answers p{margin-top:8px}
.refusal-card :is(.refusal-answers button,.refusal-tools>button,.refusal-tools [data-later-toggle],.refusal-link){
 box-sizing:border-box;font:inherit;min-height:44px;
 margin:0;padding:8px 12px;border:1px solid color-mix(in srgb,var(--ink) 50%,var(--card));
 border-radius:9px;background:transparent;color:var(--ink)}
.refusal-card .refusal-answers button[data-refusal-answer]{width:100%;font-weight:600}
.refusal-card .refusal-answers .primary{color:var(--filled-accent-ink,#fff);
 background:var(--filled-accent,var(--accent));border-color:var(--accent)}
.refusal-card .refusal-answers button:disabled{opacity:.65;cursor:default}
.refusal-footer{position:relative;padding-top:12px;border-top:1px solid var(--line)}
.refusal-card .refusal-command{margin:0}
.refusal-command summary{width:max-content;min-height:44px;align-content:center;cursor:pointer;font-weight:600}
.refusal-tools{display:flex;gap:8px;position:absolute;inset:12px 0 auto auto}
.refusal-card .refusal-link{display:inline-flex;align-items:center;text-decoration:none}
.refusal-code{margin-top:8px;padding:12px;border:1px solid var(--line);border-radius:6px;background:var(--bg)}
.refusal-tool{margin-bottom:4px;color:var(--ink-3);font-size:13px}
.refusal-code .code-block{margin:0}
.refusal-code .code-block pre{margin:0;padding:0 42px 0 0;border:0;background:transparent;
 white-space:pre-wrap;overflow-wrap:anywhere;font:14px/1.45 ui-monospace,monospace}
.refusal-code pre code{font:inherit}
.refusal-code .code-block [data-copy-code]{top:50%;transform:translateY(-50%)}
.refusal-footer .refusal-cut{margin:0 0 4px;color:var(--ink-3);font-size:13px}
[data-refusal-editor]{margin-top:12px}
@container (max-width:440px){
 .refusal-answers{grid-template-columns:1fr}
 .refusal-tools{position:static;margin-top:8px}
}
'''


STOPS_STYLE = REFUSAL_STYLE + '''
.stops-now{margin:0 0 16px;border:1px solid var(--line);border-radius:12px;background:var(--card);overflow:hidden}
.stops-now[hidden],.stops-now [hidden]{display:none}
.stops-group{margin:0;padding:8px 12px;font-size:13px;font-weight:700;letter-spacing:.02em;text-transform:uppercase;color:var(--ink-3)}
.stops-now .stops-group{color:var(--error)}
.stops-now>p,.stops-now>[data-for-you-unavailable]{margin:0;padding:8px 12px;color:var(--ink-2)}
.stops-now .for-you-notice{color:var(--warning,var(--ink))}
.stop-row{display:grid;grid-template-columns:70px var(--list-owner-width,4.5rem) 80px 103px minmax(0,1fr)
 var(--list-state-width,14%) var(--list-next-width,21%);border-top:1px solid var(--line);
 background:color-mix(in srgb,var(--error) 5%,var(--card));box-shadow:inset 4px 0 0 var(--error);font-size:14px}
.stop-row>div{min-width:0;padding:12px 8px;overflow-wrap:anywhere}
.stop-row>.stop-number{padding-left:14px;white-space:nowrap;color:var(--ink-2)}
.stop-row>.stop-owner,.stop-row>.stop-producer{color:var(--ink-2)}
.stop-row>.stop-item{grid-column:5}
.stop-item h2{margin:0 0 4px;font-size:15px;line-height:1.35}
.stop-item p{margin:0;color:var(--ink-2)}
.stop-item p+p,.stop-item .refusal-context{margin-top:6px}
.stop-item .stop-chain{font-size:12.5px;color:var(--ink-3)}
.stop-no-item{color:var(--ink-3)}
.stop-state{display:flex;flex-direction:column;align-items:flex-start;gap:3px;font-size:12.5px}
.stop-pill{border-radius:6px;padding:1px 8px;font-size:12px;font-weight:700}
.stop-pill.stop-go{color:var(--accent);background:color-mix(in srgb,var(--accent) 16%,transparent)}
.stop-pill.stop-refused{color:var(--error);background:color-mix(in srgb,var(--error) 16%,transparent)}
.stop-pill.stop-command{color:var(--warning);background:color-mix(in srgb,var(--warning) 16%,transparent)}
.stop-pill.stop-rebuild{color:var(--done,var(--ink));background:color-mix(in srgb,var(--done,var(--ink)) 16%,transparent)}
.stop-stops{color:var(--error);font-weight:600}
.stop-waits{color:var(--ink-3)}
.stop-waits.old-request{color:var(--warning)}
.stop-next{display:grid;gap:6px;align-content:start;font-size:13px}
.stop-next p{margin:0;color:var(--ink-2)}
.stop-next .refusal-card{font-size:13px}
.stop-next .refusal-answers{gap:8px;margin:0 0 6px}
.stop-next .refusal-footer{padding-top:6px;border:0}
.stop-next .refusal-tools{position:static;flex-wrap:wrap;margin-top:6px}
.stop-next .refusal-card :is(.refusal-answers button,.refusal-tools>button,.refusal-tools [data-later-toggle],.refusal-link){min-height:32px;padding:3px 10px}
.stop-go-controls{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.stop-go-controls form{margin:0}
.stop-next button{min-height:32px;margin:0;padding:3px 12px;border:1px solid color-mix(in srgb,var(--ink) 45%,var(--card));
 border-radius:7px;background:transparent;color:var(--ink);font:inherit;font-weight:600;cursor:pointer}
.stop-next button.primary{border-color:var(--accent);background:var(--filled-accent,var(--accent));color:var(--filled-accent-ink,#fff)}
.stop-next button.stop-refuse{color:var(--error);border-color:color-mix(in srgb,var(--error) 60%,var(--card))}
.stop-next a{color:var(--accent)}
.for-you-close{display:flex;flex-wrap:wrap;align-items:center;gap:8px;color:var(--ink-2)}
.for-you-instruction{color:var(--ink-2)}
.stop-next .code-block{margin:0}
.stop-next pre{margin:0;background:var(--bg);border-color:var(--line);padding:5px 42px 5px 10px}
.stop-next [data-copy-code]{top:50%;transform:translateY(-50%)}
.for-you-question{display:grid;gap:6px;min-width:0}
.for-you-question h3{font-size:inherit;margin:4px 0 0}
.for-you-question ul{margin:0;padding-inline-start:24px;color:var(--ink-2)}
.for-you-facts{display:grid;gap:4px}
.for-you-facts strong,.for-you-question strong{color:var(--ink)}
@media(max-width:960px){
 .stop-row{grid-template-columns:72px minmax(0,1fr)}
 .stop-row>:is(.stop-producer,.stop-item,.stop-state,.stop-next){grid-column:1/-1;padding-block:4px}
 .stop-row>.stop-owner{text-align:right}
}
'''

# Studio sends each Go and No answer through this function.
GO_SCRIPT = r'''
async function sendGoAnswer(path,data,hide,restore,notice){
 hide();
 let response,result;
 try{
  response=await fetch(path,{method:'POST',body:data,headers:{'X-Review-Delivery-Result':'go'}});
  result=await response.json();
  if(!response.ok) throw new Error(result.reason || 'HTTP '+response.status);
 }catch(error){
  restore(error.message || String(error),response?.status<500);
  return;
 }
 if(result.send_failure) notice('Not sent: '+result.send_failure);
 return result;
}
'''

# The Studio runs this script inside its own script, so the rows use the Studio item dialog.
STOPS_SCRIPT = GO_SCRIPT + r'''
// List 3193: the things that stop work now show above the Needs me rows, oldest first.
function createStopsNow({section,openItem,itemRoot,dialog,seconds,changed,enabled=true}){
 if(!enabled) return {section,count:()=>0,listKeys:()=>new Set(),show(){}};
 const cards=section.querySelector('[data-for-you-cards]');
 const notice=section.querySelector('[data-for-you-notice]');
 const sent=section.querySelector('[data-for-you-answer-sent]');
 const unavailable=section.querySelector('[data-for-you-unavailable]');
 const readError=unavailable.querySelector('[data-for-you-read-error]');
 const partial=unavailable.querySelector('[data-for-you-partial]');
 const sources=unavailable.querySelector('[data-for-you-sources]');
 const countLabel=section.querySelector('[data-stops-count]');
 const path=section.dataset.stopsPath,reviewPath=section.dataset.reviewPath;
 const pending=new Set(),cleared=new Set(),loadingFailures=new WeakSet();
 let shown=false,count=0,heldCount=0,keys='',reading=null,applied=0;
 function drawUnavailable(){
  unavailable.hidden=readError.hidden && sources.hidden && partial.hidden;
 }
 // A row leaves at the press. It comes back only when its action fails.
 function held(card){
  const id=card.dataset.clearId;
  return pending.has(card.dataset.action) || cleared.has(card.dataset.action) || card.dataset.refusalDelivery==='sending' ||
   (id!==undefined && (pending.has(id) || cleared.has(id)));
 }
 function drawCards(){
  let visible=0,hidden=0;
  for(const card of cards.querySelectorAll('[data-action]')){
   card.hidden=held(card);
   if(card.hidden) hidden++;
   else visible++;
  }
  countLabel.textContent=String(visible);
  section.hidden=!shown || (!visible && unavailable.hidden && notice.hidden && sent.hidden);
  // The console count leaves out the held rows, so a row and its count leave at the press.
  const shownKeys=[...cards.querySelectorAll('[data-list-key]:not([hidden])')].map(card=>card.dataset.listKey).join('\n');
  if(visible!==count || hidden!==heldCount || shownKeys!==keys){
   count=visible;heldCount=hidden;keys=shownKeys;
   changed({held:hidden});
  }
 }
 async function readFailure(status){
  if(loadingFailures.has(status)) return;
  loadingFailures.add(status);
  const query=new URLSearchParams({'answer-failure':status.dataset.refusalFailure});
  try{
   const response=await fetch(path+'?'+query,{cache:'no-store',signal:AbortSignal.timeout(pageRequestSeconds()*1000)});
   if(!response.ok) return;
   const {error}=await response.json();
   if(status.isConnected && typeof error==='string'){
    status.textContent='Answer saved. Delivery failed: '+error;
    status.removeAttribute('data-refusal-failure');
   }
  }catch{
   // Keep the failure notice visible. Try the detail again after the next refresh.
  }finally{
   loadingFailures.delete(status);
  }
 }
 function apply(fresh){
  const refusalsComplete=fresh?.hasAttribute('data-refusal-read-complete');
  const button=document.activeElement;
  const focused=button?.matches('[data-copy-code]') && cards.contains(button) && button.closest('[data-action]')?.dataset.action;
  const old=new Map([...cards.querySelectorAll('[data-action]')].map(node=>[node.dataset.action,node]));
  const next=[...(fresh?.querySelectorAll('[data-action]') ?? [])].map(node=>{
   const previous=old.get(node.dataset.action);
   old.delete(node.dataset.action);
   if(previous && (pending.has(previous.dataset.action) || previous.dataset.cardRevision===node.dataset.cardRevision)) return previous;
   const failure=previous?.querySelector('[data-go-failure]');
   if(failure) node.querySelector('h2').parentElement.append(failure);
   previous?.replaceWith(node);
   return node;
  });
  for(const node of old.values()){
   const hasDelivery=node.hasAttribute('data-refusal-delivery');
   // A failed read keeps the rows. A read without them removes them.
   if(!fresh || pending.has(node.dataset.action) || (hasDelivery && !refusalsComplete)) next.push(node);
   else{
    if(hasDelivery) sent.hidden=false;
    node.remove();
   }
  }
  // Move only the rows that change place. A moved row loses the text selection in it.
  const keep=new Set(next);
  for(const child of [...cards.children]) if(!keep.has(child)) child.remove();
  next.forEach((node,index)=>{if(cards.children[index]!==node) cards.insertBefore(node,cards.children[index] ?? null);});
  if(fresh){
   cards.dataset.clearToken=fresh.dataset.clearToken ?? '';
   if(fresh.hasAttribute('data-count')) cards.dataset.count=fresh.dataset.count;
   else delete cards.dataset.count;
  }
  readError.hidden=Boolean(fresh?.hasAttribute('data-count'));
  partial.hidden=fresh?.querySelector('[data-for-you-partial]')?.hidden!==false;
  sources.textContent=fresh?.querySelector('[data-for-you-sources]')?.textContent ?? '';
  sources.hidden=!sources.textContent;
  applied++;
  drawUnavailable();
  if(focused && !button.isConnected){
   cards.querySelector('[data-action="'+CSS.escape(focused)+'"] [data-copy-code]')?.focus({preventScroll:true});
  }
  drawCards();
  if(fresh) for(const status of cards.querySelectorAll('[data-refusal-failure]')) void readFailure(status);
 }
 function refresh(){
  reading ??= (async()=>{
   try{
    const response=await fetch(path,{cache:'no-store',signal:AbortSignal.timeout(pageRequestSeconds()*1000)});
    if(!response.ok) throw new Error('The actions could not be read.');
    const page=new DOMParser().parseFromString(await readCompleteDetail(response,'The actions could not be read.'),'text/html');
    const fresh=page.querySelector('[data-for-you-cards]');
    if(!fresh) throw new Error('The page has no action list.');
    apply(fresh);
   }catch{
    apply(null);
   }finally{
    reading=null;
   }
  })();
  return reading;
 }
 async function clearCard(button){
  const card=button.closest('[data-clear-id]'),id=card.dataset.clearId;
  if(pending.has(id) || pending.has(card.dataset.action) || cleared.has(id)) return;
  const title=card.querySelector('h2').textContent;
  const closing=button.hasAttribute('data-for-you-close');
  notice.hidden=true;notice.textContent='';
  pending.add(id);drawCards();
  try{
   const response=await heldFetch(section.dataset.clearPath,{
    method:'POST',body:new URLSearchParams({token:cards.dataset.clearToken ?? '',card:id}),
    requestTimeoutSeconds:pageRequestSeconds(),undoText:closing ? 'Closed.' : 'Cleared.',
   },null);
   if(!response.ok){
    const reply=await response.json().catch(()=>null);
    throw new Error(reply?.reason || (closing ? 'The close failed.' : 'The clear failed.'));
   }
   cleared.add(id);
   void refresh();
  }catch(error){
   if(!(error instanceof SendUndone)){
    notice.textContent=(closing ? 'Could not close ' : 'Could not clear ')+title+'. '+(error.message || 'Try again.');
    notice.hidden=false;
   }
  }finally{
   pending.delete(id);drawCards();
   if(!cleared.has(id) && document.activeElement===document.body){
    cards.querySelector('[data-clear-id="'+CSS.escape(id)+'"] [data-for-you-clear]')?.focus({preventScroll:true});
   }
  }
 }
 async function answerRefusal(button){
  const card=button.closest('[data-action]'),key=card.dataset.action;
  const status=card.querySelector('[data-refusal-status]');
  const buttons=[...card.querySelectorAll('[data-refusal-answer]')];
  if(pending.has(key) || pending.has(card.dataset.clearId)) return;
  const link=card.querySelector('[data-refusal-control]');
  const item=new URLSearchParams(new URL(link.href).hash.slice(1)).get('item');
  const query=new URLSearchParams({body:key,view:'studio-inline',item});
  pending.add(key);
  sent.hidden=true;
  buttons.forEach(choice=>choice.disabled=true);
  drawCards();
  let saved=false;
  try{
   const response=await fetch(reviewPath+'?'+query,{cache:'no-store',signal:AbortSignal.timeout(pageRequestSeconds()*1000)});
   if(!response.ok) throw new Error('This question is no longer available.');
   const template=document.createElement('template');
   template.innerHTML=await response.text();
   const form=template.content.querySelector('[data-review-form]');
   const choice=form?.querySelector('[data-refusal-answer="'+CSS.escape(button.dataset.refusalAnswer)+'"]');
   if(!choice) throw new Error('This question changed. Check it again before answering.');
   const data=new URLSearchParams(new FormData(form));
   data.set('outcome','answer');data.set('feedback',choice.dataset.refusalAnswer);
   const receiver=sendReceiver(choice);
   if(receiver!==undefined) data.set('receiver',receiver ?? '');
   const answer=await heldFetch(reviewPath,{method:'POST',body:data,headers:{'X-Review-Delivery-Result':'studio-answer'},
    requestTimeoutSeconds:pageRequestSeconds()},null);
   const result=await answer.json().catch(()=>null);
   if(!answer.ok) throw new Error(result?.reason || 'The answer failed.');
   if(!result?.words_saved) throw new Error('Could not confirm that the answer saved.');
   saved=true;
   card.setAttribute('data-refusal-delivery','sending');
  }catch(error){
   status.textContent=error.message || 'The answer failed.';status.hidden=false;
  }finally{
   pending.delete(key);drawCards();
   if(saved) void refresh();
   else{
    buttons.forEach(choice=>choice.disabled=false);
    if(document.activeElement===document.body) button.focus({preventScroll:true});
   }
  }
 }
 // Ask question and Later open the question item, then press the same control in it.
 function openRefusalControl(link){
  const selector=link.dataset.refusalControl==='ask' ? '[data-refusal-ask]' : '[data-later-toggle]';
  const key=link.closest('[data-action]').dataset.action;
  const control='[data-studio-question-card="'+CSS.escape(key)+'"] '+selector;
  const root=itemRoot();
  const observer=new MutationObserver(activate);
  function activate(){
   const button=root.querySelector(control);
   if(!button) return;
   observer.disconnect();
   button.click();
  }
  openItem(link);
  observer.observe(root,{childList:true,subtree:true});
  dialog().addEventListener('close',()=>observer.disconnect(),{once:true});
  activate();
 }
 async function answerGo(form){
  const card=form.closest('[data-action]'),key=card.dataset.action;
  if(pending.has(key) || cleared.has(key)) return;
  const data=new URLSearchParams(new FormData(form));
  data.set('page',location.href);
  const report=(target,message)=>{
   target.textContent=message+' ('+data.get('id')+')';
   target.hidden=false;
  };
  const result=await sendGoAnswer(form.action,data,()=>{
   card.querySelector('[data-go-failure]')?.remove();
   pending.add(key);
   drawCards();
  },reason=>{
   const failure=document.createElement('p');
   failure.dataset.goFailure='';
   failure.className='for-you-notice';
   failure.setAttribute('role','alert');
   card.querySelector('h2').parentElement.append(failure);
   report(failure,'Not sent: '+reason);
  },message=>report(notice,message));
  pending.delete(key);
  if(result) cleared.add(key);
  drawCards();
  if(result) void refresh();
 }
 section.addEventListener('submit',event=>{
  const form=event.target instanceof Element ? event.target.closest('form[data-go-box-form]') : null;
  if(!form) return;
  event.preventDefault();
  event.stopPropagation();
  void answerGo(form);
 });
 section.addEventListener('click',event=>{
  if(!(event.target instanceof Element)) return;
  const button=event.target.closest('[data-for-you-clear]');
  if(button) void clearCard(button);
  const answer=event.target.closest('[data-refusal-answer]');
  if(answer) void answerRefusal(answer);
  const plain=event.button===0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;
  const control=event.target.closest('[data-refusal-control]');
  if(control && plain && !event.defaultPrevented){
   event.preventDefault();
   openRefusalControl(control);
   return;
  }
  const link=event.target.closest('a[data-review-item-link],a[data-list-linked-card]');
  if(link && plain && !event.defaultPrevented){
   event.preventDefault();
   openItem(link);
  }
 });
 // Retry hides the failure at the press. A refresh that applies nothing shows it again.
 section.querySelector('[data-for-you-retry]').addEventListener('click',async()=>{
  const before=applied;
  unavailable.hidden=true;
  try{await refresh();}
  finally{if(applied===before) drawUnavailable();}
 });
 addEventListener('focus',()=>void refresh());
 document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible') void refresh();});
 addEventListener('message',event=>{
  if(event.origin===location.origin && event.data==='for-you-completed') void refresh();
 });
 (function schedule(){
  setTimeout(async()=>{
   if(document.visibilityState==='visible') await refresh();
   schedule();
  },Math.max(1,Number(seconds()) || 15)*1000);
 })();
 void refresh();
 return {
  section,
  /** The rows that stop work now and that nate has not answered yet. */
  count:()=>count,
  /** The keys of the List rows that a shown row that stops work now repeats. */
  listKeys:()=>new Set(keys ? keys.split('\n') : []),
  show(value){
   if(shown===value) return;
   shown=value;
   drawCards();
  },
 };
}
'''
