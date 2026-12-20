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
from scripts.lib.user_zone import shown_time, user_zone
from scripts.production import refused_actions, staff, the_list, update_registration
from scripts.review_links import change_browser, change_page, for_you, item_links, page_frame, page_version, staff_names
from scripts.review_links.for_you_rows import ActionRequesterName, ForYouRow, Requesters, machine_location
from scripts.review_links.refusal_answer_index import RefusalAnswerFailed, RefusalAnswerSending

PAGE_PATH = "/console/for-you.html"
CLEAR_PATH = "/console/for-you-clear"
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
    waits = f'<span class="stop-waits">{waits_text(moment, today)}</span>' if moment is not None else ''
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


def card(row: ForYouRow, *,
         names: staff_names.StaffNames | staff_names.NameReading = staff_names.NameReading.CURRENT,
         targets: Mapping[int, item_links.ItemLinkTarget] = item_links.NO_ITEM_TARGETS,
         requesters: Requesters | None = None, zone: tzinfo | None = None, today: datetime | None = None) -> str:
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
    content = item + state + next_step
    revision = hashlib.sha256((card_id + "\0" + content).encode()).hexdigest()
    attributes = (f' data-action="{html.escape(row.key, quote=True)}"' + style + clear_attr + focus_attr + delivery_attr
                  + f' data-card-revision="{revision}"')
    return stop_row(attributes, number=_number(row, targets), senders=senders, item=item, state=state,
                    next_step=next_step, moment=moment)


def render(*, clear_token: str = "", delivery_status: change_page.DeliveryStatus | None = None) -> bytes:
    """Render the open cards with the shared page heading and live status."""
    started, read_at = time.perf_counter(), time.time()
    snapshot = for_you.read_for_console(include_running_revision=True, delivery_status=delivery_status)
    settings = conf.read("review_links")
    heading = page_frame.title("For you", "review", SCRIPT_VERSION)
    return _render(snapshot, started, read_at, heading, settings.number("page_refresh_seconds"),
                   settings.whole("page_request_timeout_seconds"), clear_token)


def unavailable() -> bytes:
    """Keep live refresh available even if the settings cannot be read."""
    started, read_at = time.perf_counter(), time.time()
    heading = page_frame.title("For you", "review", SCRIPT_VERSION, status_options={
        "roundTripLimit": 1, "renderLimit": 1, "readingDelay": 1, "ageLimit": 45,
    })
    return _render(None, started, read_at, heading, 15, 15)


def _render(snapshot: for_you.ForYouSnapshot | None, started: float, read_at: float, heading: str,
            refresh_seconds: float, request_timeout_seconds: int, clear_token: str = "") -> bytes:
    count_attr, cards = "", ""
    show_empty = show_partial = False
    sources = dict.fromkeys(source.source for source in snapshot.unavailable) if snapshot is not None else {}
    if snapshot is not None and isinstance(count := snapshot.count_with_current_stores(allow_partial=True),
                                           for_you.KnownOpenCount):
        count_attr = f' data-count="{count.value}"'
        open_count = snapshot.open_count
        if isinstance(open_count, for_you.KnownOpenCount):
            count_attr += ' data-count-confirmed'
        elif isinstance(open_count, for_you.PartialOpenCount):
            count_attr += ' data-count-partial'
            show_partial = open_count.affected_parts != (for_you.ForYouCountPart.REBUILD_COMPARISON,)
            if show_partial:
                count_attr += ' data-count-stale'
        if (not isinstance(open_count, for_you.PartialOpenCount)
                or for_you.ForYouCountPart.REFUSAL_QUESTIONS not in open_count.affected_parts):
            count_attr += ' data-refusal-read-complete'
        rows = snapshot.open_rows
        try:
            names = staff_names.StaffNames(snapshot.members)
        except (OSError, conf.Unusable):
            names = staff_names.StaffNames(snapshot.members, read_colors=False)
        targets = _item_targets(rows, snapshot.members)
        if rows:
            requesters = Requesters(names.members)
            zone = user_zone() if any(row.created_at for row in rows) else None
            cards = ''.join(card(row, names=names, targets=targets, requesters=requesters, zone=zone) for row in rows)
        show_empty = count.value == 0 and not show_partial
    else:
        heading = heading.replace('data-page-facts', f'data-page-facts data-read-error="{READ_ERROR}"', 1)
    source_notice = f"Unavailable sources · {', '.join(sources)}." if sources else ""
    empty_hidden = "" if show_empty else " hidden"
    partial_hidden = "" if show_partial else " hidden"
    read_error_hidden = " hidden" if count_attr else ""
    sources_hidden = "" if source_notice else " hidden"
    unavailable_hidden = " hidden" if count_attr and not (source_notice or show_partial) else ""
    body = (STYLE + heading
            + '<p class="for-you-notice" data-for-you-notice role="alert" hidden></p>'
            + '<p data-for-you-answer-sent role="status" hidden>Answer sent.</p>'
            + f'<div data-for-you-cards data-refresh-seconds="{refresh_seconds}" '
            + f'data-clear-token="{html.escape(clear_token, quote=True)}" '
            + f'data-review-path="{REVIEW_PATH}" '
            + f'data-request-timeout-seconds="{request_timeout_seconds}"{count_attr}>'
            + f'<p data-for-you-empty role="status"{empty_hidden}>Nothing needs you now.</p>'
            + f'<p data-for-you-partial role="status"{partial_hidden}>{PARTIAL_READ}</p>'
            + f'<div data-for-you-unavailable{unavailable_hidden}>'
            + f'<p data-for-you-read-error role="status"{read_error_hidden}>{READ_ERROR}</p>'
            + f'<p data-for-you-sources role="status"{sources_hidden}>{html.escape(source_notice)}</p>'
            + '<button type="button" class="button-outline" data-for-you-retry>Retry</button></div>'
            + cards + '</div>' + page_frame.LIST_ITEM_DIALOG
            + '<script>' + page_frame.REFRESH_SCRIPT + page_frame.HELD_SEND_SCRIPT
            + page_frame.LIST_ITEM_DIALOG_SCRIPT + SCRIPT + '</script>')
    return page_frame.complete_detail(page_frame.rendered(change_page.document(body, "For you"), started, read_at))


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


STYLE = '<style>' + item_links.NUMBER_STYLE + REFUSAL_STYLE + '''
main{max-width:none}
[data-for-you-cards]{display:grid;gap:12px;margin-top:22px;font:15px/1.45 system-ui,sans-serif}
[data-for-you-cards]>[hidden]{display:none}
.for-you-refusal{box-sizing:border-box;width:min(720px,100%);margin-inline:auto;padding:24px;border:1px solid var(--line);
 border-radius:12px;background:var(--card)}
.for-you-refusal [role="status"]{margin:8px 0 0;color:var(--ink-2)}
.for-you-card{display:grid;grid-template-columns:minmax(0,1.55fr) minmax(0,1fr);gap:24px;
padding:20px 22px;border-radius:12px;border:1px solid var(--line);background:var(--card)}
.for-you-card h2{font-size:18px;margin:0 0 6px}
.for-you-card p{margin:0;color:var(--ink-2)}
.for-you-card p[role="status"]{overflow-wrap:anywhere}
.for-you-question{display:grid;gap:8px;min-width:0}
.for-you-question h3{font-size:inherit;margin:4px 0 0}
.for-you-question ul{margin:0;padding-inline-start:24px;color:var(--ink-2)}
.for-you-question strong{color:var(--ink)}
.for-you-facts{display:grid;gap:5px}
.for-you-facts strong{color:var(--ink)}
.for-you-requesters{display:grid;grid-template-columns:90px minmax(0,1fr);gap:5px 16px;
 margin:12px 0;color:var(--ink);font-size:13px}
.for-you-requesters dt{color:var(--ink-3)}
.for-you-requesters dd{margin:0;overflow-wrap:anywhere}
.for-you-requesters dd:last-child{color:var(--ink-3);white-space:nowrap}
.for-you-notice{margin:16px 0 0;color:var(--warn,var(--ink))}
.for-you-close{display:flex;flex-wrap:wrap;align-items:center;gap:9px;margin-top:5px;color:var(--ink-2);font-size:13px}
.for-you-close button{min-height:0;margin:0;padding:3px 9px;border-radius:9px;line-height:18px;font-family:inherit;font-size:inherit;
 background:transparent;color:var(--ink);cursor:pointer}
.for-you-card .for-you-instruction{font-weight:600;color:var(--ink);margin:0 0 7px}
.for-you-card .code-block{margin:0}
.for-you-card pre{background:var(--bg);border-color:var(--line);padding:9px 42px 9px 12px}
.for-you-card [data-copy-code]{top:50%;transform:translateY(-50%)}
@media (max-width:680px){.for-you-card{grid-template-columns:1fr;gap:14px}}
</style>'''

# The page that stays open owns the request, even when the Studio dialog closes.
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

SCRIPT = page_frame.DETAIL_END_SCRIPT + r'''(() => {
''' + GO_SCRIPT + r'''
 const cards=document.querySelector('[data-for-you-cards]');
 const empty=cards.querySelector('[data-for-you-empty]');
 const partial=cards.querySelector('[data-for-you-partial]');
 const unavailable=cards.querySelector('[data-for-you-unavailable]');
 const readError=unavailable.querySelector('[data-for-you-read-error]');
 const sources=unavailable.querySelector('[data-for-you-sources]');
 const notice=document.querySelector('[data-for-you-notice]');
 const sent=document.querySelector('[data-for-you-answer-sent]');
 const pending=new Set(),cleared=new Set();
 let applied=0;
 function drawUnavailable(){
  unavailable.hidden=readError.hidden && sources.hidden && partial.hidden;
 }
 const loadingFailures=new WeakSet();
 async function readFailure(status){
  if(loadingFailures.has(status)) return;
  loadingFailures.add(status);
  const query=new URLSearchParams({'answer-failure':status.dataset.refusalFailure});
  try{
   const response=await fetch(location.pathname+'?'+query,{cache:'no-store',signal:pageRequestSignal()});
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
 function readFailures(){
  for(const status of cards.querySelectorAll('[data-refusal-failure]')) void readFailure(status);
 }
 // A card leaves at the press. It comes back only when its action fails.
 function held(card){
  const id=card.dataset.clearId;
  return pending.has(card.dataset.action) || cleared.has(card.dataset.action) || card.dataset.refusalDelivery==='sending' ||
   (id!==undefined && (pending.has(id) || cleared.has(id)));
 }
 function drawCards(){
  let hidden=0;
  for(const card of cards.querySelectorAll('[data-action]')){
   card.hidden=held(card);
   if(card.hidden) hidden++;
  }
  cards.dataset.hiddenCount=String(hidden);
  empty.hidden=!cards.hasAttribute('data-count') || Number(cards.dataset.count)!==hidden || !partial.hidden;
  const frame=window.frameElement;
  frame?.toggleAttribute('data-clear-pending',pending.size>0);
  frame?.dispatchEvent(new Event('for-you-snapshot',{bubbles:true}));
 }
 function apply(fresh){
  const refusalsComplete=fresh?.hasAttribute('data-refusal-read-complete');
  const button=document.activeElement;
  const focused=button?.matches('[data-copy-code]') && button.closest('[data-action]')?.dataset.action;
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
   if(pending.has(node.dataset.action) || (hasDelivery && !refusalsComplete)) next.push(node);
   else{
    if(hasDelivery) sent.hidden=false;
    node.remove();
   }
  }
  let previous=unavailable;
  for(const node of next){
   if(previous.nextElementSibling!==node) previous.after(node);
   previous=node;
  }
  for(const name of ['data-count','data-count-confirmed','data-count-partial','data-count-stale']){
   const value=fresh?.getAttribute(name);
   if(value==null) cards.removeAttribute(name);
   else cards.setAttribute(name,value);
  }
  partial.hidden=fresh?.querySelector('[data-for-you-partial]')?.hidden!==false;
  cards.dataset.clearToken=fresh?.dataset.clearToken ?? '';
  readError.hidden=cards.hasAttribute('data-count');
  sources.textContent=fresh?.querySelector('[data-for-you-sources]')?.textContent ?? '';
  sources.hidden=!sources.textContent;
  applied++;
  drawUnavailable();
  if(focused && !button.isConnected){
   cards.querySelector('[data-action="'+CSS.escape(focused)+'"] [data-copy-code]')?.focus({preventScroll:true});
  }
  drawCards();
  if(fresh) readFailures();
 }
 async function clearCard(button){
  const card=button.closest('[data-clear-id]'),id=card.dataset.clearId;
  if(pending.has(id) || pending.has(card.dataset.action) || cleared.has(id)) return;
  const title=card.querySelector('h2').textContent;
  const closing=button.hasAttribute('data-for-you-close');
  notice.hidden=true;notice.textContent='';
  pending.add(id);drawCards();
  try{
   const response=await heldFetch('/console/for-you-clear',{
    method:'POST',body:new URLSearchParams({token:cards.dataset.clearToken,card:id}),
    requestTimeoutSeconds:pageRequestSeconds(),undoText:closing ? 'Closed.' : 'Cleared.',
   },null);
   if(!response.ok){
    const reply=await response.json().catch(()=>null);
    throw new Error(reply?.reason || (closing ? 'The close failed.' : 'The clear failed.'));
   }
   cleared.add(id);
   void live.refresh(true);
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
  const path=cards.dataset.reviewPath;
  const query=new URLSearchParams({body:key,view:'studio-inline',item});
  pending.add(key);
  sent.hidden=true;
  buttons.forEach(choice=>choice.disabled=true);
  drawCards();
  let saved=false;
  try{
   const response=await fetch(path+'?'+query,{cache:'no-store',signal:pageRequestSignal()});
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
   const answer=await heldFetch(path,{method:'POST',body:data,headers:{'X-Review-Delivery-Result':'studio-answer'},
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
   if(saved) void live.refresh(true);
   else{
    buttons.forEach(choice=>choice.disabled=false);
    if(document.activeElement===document.body) button.focus({preventScroll:true});
   }
  }
 }
 function openRefusalControl(link){
  const selector=link.dataset.refusalControl==='ask' ? '[data-refusal-ask]' : '[data-later-toggle]';
  const key=link.closest('[data-action]').dataset.action;
  const card='[data-studio-question-card="'+CSS.escape(key)+'"]';
  const loaded=()=>{
   const child=bugFrame.contentDocument;
   if(!bugDialog.open || !child?.body) return;
   const observer=new MutationObserver(activate);
   function activate(){
    const button=child.querySelector(card+' '+selector);
    if(!button) return;
    observer.disconnect();
    button.click();
   }
   observer.observe(child.body,{childList:true,subtree:true});
   bugDialog.addEventListener('close',()=>observer.disconnect(),{once:true});
   activate();
  };
  bugFrame.addEventListener('load',loaded,{once:true});
  bugDialog.addEventListener('close',()=>bugFrame.removeEventListener('load',loaded),{once:true});
 }
 async function refresh(_supersede,current){
  try{
   const response=await fetch(location.pathname,{cache:'no-store',signal:pageRequestSignal()});
   if(!response.ok) throw new Error('The actions could not be read.');
   const page=new DOMParser().parseFromString(await readCompleteDetail(response,'The actions could not be read.'),'text/html');
   if(!current()) return;
   const fresh=page.querySelector('[data-for-you-cards]');
   if(!fresh) throw new Error('The page has no action list.');
   const facts=pageRefreshFacts(page);
   live.setStatusLimits(page.querySelector('[data-page-status]')?.dataset.statusOptions);
   apply(fresh);
   const restart=cards.dataset.refreshSeconds!==fresh.dataset.refreshSeconds;
   cards.dataset.refreshSeconds=fresh.dataset.refreshSeconds;
   cards.dataset.requestTimeoutSeconds=fresh.dataset.requestTimeoutSeconds;
   if(restart) live.restart();
   // A selection can defer the reload after the cards and count update.
   reloadForNewScript(page,()=>pending.size>0);
   return facts;
  }catch(error){
   if(current()) apply(null);
   throw error;
  }
 }
 const live=createPageRefresh(refresh,()=>cards.dataset.refreshSeconds);
 bugFrame.addEventListener('studio-go',async event=>{
  const {path,body}=event.detail,data=new URLSearchParams(body);
  const key='list-go/'+[data.get('keeper'),data.get('id'),data.get('ask')].join('/');
  const card=cards.querySelector('[data-action="'+CSS.escape(key)+'"]');
  if(!bugDialog.open || !card) return;
  event.preventDefault();
  if(pending.has(key) || cleared.has(key)) return;
  const report=(target,message)=>{
   target.textContent=message+' ('+data.get('id')+')';
   target.hidden=false;
  };
  const result=await sendGoAnswer(path,data,()=>{
   card.querySelector('[data-go-failure]')?.remove();
   pending.add(key);
   drawCards();
   bugDialog.close();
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
  if(result) void live.refresh(true);
 });
 cards.addEventListener('click',event=>{
  const button=event.target.closest('[data-for-you-clear]');
  if(button) void clearCard(button);
  const answer=event.target.closest('[data-refusal-answer]');
  if(answer) void answerRefusal(answer);
  const control=event.target.closest('[data-refusal-control]');
  if(control && !event.defaultPrevented && event.button===0 && !event.metaKey && !event.ctrlKey &&
     !event.shiftKey && !event.altKey) openRefusalControl(control);
 });
 // Retry hides the failure at the press. A refresh that applies nothing shows it again.
 cards.querySelector('[data-for-you-retry]').addEventListener('click',async()=>{
  const before=applied;
  unavailable.hidden=true;
  try{await live.refresh(true);}
  finally{if(applied===before) drawUnavailable();}
 });
 addEventListener('focus',()=>live.refresh());
 addEventListener('message',event=>{
  if(event.origin===location.origin && event.data==='for-you-completed' &&
     (event.source===parent || event.source===bugFrame.contentWindow)) live.refresh(true);
 });
 drawCards();
 readFailures();
})();'''

SCRIPT_VERSION = page_version.script_version(change_page.DOCUMENT_ASSETS, STYLE, READ_ERROR, PARTIAL_READ,
                                             page_frame.REFRESH_SCRIPT, page_frame.HELD_SEND_SCRIPT,
                                             page_frame.LIST_ITEM_DIALOG, page_frame.LIST_ITEM_DIALOG_SCRIPT, SCRIPT)
