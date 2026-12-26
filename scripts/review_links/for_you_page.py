"""Render the open actions that need the user."""
from __future__ import annotations

import hashlib
import html
import re
import time
from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import datetime, tzinfo
from functools import partial
from pathlib import Path
from typing import Literal, NamedTuple

from scripts.for_you.action import ActionListItem
from scripts.lib import conf
from scripts.lib.user_zone import shown_time, user_zone
from scripts.production import refused_actions, staff, the_list, update_registration
from scripts.rebuild import need
from scripts.statusline import rebuild_row
from scripts.review_links import change_browser, change_page, for_you, go_ledger, item_links, new_item_dialog, page_frame, pasted_image, review_items, staff_names, unapplied_saves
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


def request_stamp(created_at: str, zone: tzinfo) -> str:
    """Keep the other requests visible when a time has no local date."""
    try:
        shown = need.request_time(created_at).astimezone(zone)
    except (ValueError, OverflowError):
        return 'Not recorded'
    label = f'{shown:%b} {shown.day}, {shown:%H:%M %Z}'
    return f'<time datetime="{shown.isoformat()}">{label}</time>'


class ActionDetails(NamedTuple):
    facts: str
    rebuild: str


def action_details(row: ForYouRow, names: staff_names.StaffNames, zone: tzinfo) -> ActionDetails:
    """Show the request time, the place that no instruction names, and the rebuild history."""
    asked = row.request_time(zone)
    stamp = 'Not recorded'
    if asked is not None:
        try:
            stamp = f'<time datetime="{asked.isoformat()}">{html.escape(shown_time(asked, zone, labeled=True))}</time>'
        except OverflowError:
            pass
    fields = [('Asked at', stamp)]
    show_location = bool(row.tab or row.card_kind.direction)
    if show_location:
        fields.append(('Machine', html.escape(row.machine)))
    if show_location or not row.cwd:
        fields.append(('Working directory', html.escape(row.cwd or 'Not recorded')))
    facts = ''.join(f'<dt>{label}</dt><dd>{text}</dd>' for label, text in fields)
    if row.kind != 'rebuild':
        return ActionDetails(facts, '')
    why: list[str] = []
    for request in row.requests:
        name = names.html(request.requester_reference, request.requested_by or 'Not recorded')
        when = request_stamp(request.created_at, zone)
        text = ('<span>' + html.escape(request.reason) + '</span>' if request.reason
                else f'<span class="rebuild-secondary">{need.NO_REASON}</span>')
        why.append(f'<li>{text}<small>{name} · {when}</small></li>')
    history = '<ul class="rebuild-why">' + ''.join(why) + '</ul>' if why else ''
    comparison = (f'<p>{html.escape(row.reason or rebuild_row.CHANGES_NOT_READ)}</p>'
                  if row.reason or not why else '')
    reason = '<section><h3>Why</h3>' + history + comparison + '</section>'
    if not row.running_revision:
        reason += '<p class="rebuild-secondary">The running revision is unknown.</p>'
    reason += '<p><a href="/console/?page=rebuilds" target="_top">Rebuild details</a></p>'
    return ActionDetails(facts, reason)


def _linked_texts(row: ForYouRow) -> Iterator[str]:
    """Give the HTML of each text of a row that can name items and tags. A command is not one of them."""
    texts = [row.title, row.waits, *(request.reason for request in row.requests)]
    if (decision := row.decision) is not None:
        texts.extend((decision.approves, decision.after_go, decision.if_nothing))
    if row.refusal is not None:
        texts.extend((row.refusal.context, *(answer.effect for answer in row.refusal.answers)))
    else:
        # A Go row and a rebuild row show the reason in one paragraph. A question and an action row split it.
        texts.append(row.reason)
        yield _refusal_body(row.reason).reason if row.is_question_card else change_browser.question_paragraphs(row.reason)
    yield from (f'<p>{html.escape(text)}</p>' for text in texts)


def _item_targets(rows: tuple[ForYouRow, ...],
                  members: staff.StaffSnapshot) -> item_links.LinkTargets:
    """Read only the List items that the rows name. Read the known tags only when a text has a #word."""
    # Read each text apart, so an open code fence in one text does not hide the links of a different text.
    texts = [text for row in rows for text in _linked_texts(row)]
    numbers = {row.item.number for row in rows if isinstance(row.item, ActionListItem) and row.question_target is None}
    numbers.update(number for text in texts for number in item_links.reference_numbers(text))
    tags = the_list.known_tags() if any(True for text in texts for _ in item_links.reference_tags(text)) else frozenset[str]()
    if not numbers and not tags:
        return item_links.NO_ITEM_TARGETS
    aliases: dict[Path, list[staff.StaffId]] = {}
    items = the_list.display_list_references(numbers, aliases=aliases)
    found = (item_links.item_target(keeper, item) for keeper, item in items)
    return item_links.LinkTargets(item_links.item_link_targets(found, members, folder_aliases=aliases), tags)


def question_link(row: ForYouRow, *, label: str = '', control: Literal['', 'ask', 'later'] = '') -> str:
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
    style = {'': '', 'ask': item_links.ASK_LINK, 'later': ' data-refusal-control="later"'}[control]
    return item_links.studio_dialog_link(href, label, style=style, review_overlay=True)


class LegacyRefusal(NamedTuple):
    reason: str
    detail: str


def _refusal_body(text: str) -> LegacyRefusal:
    """Render the stored command with the shared question renderer and code block."""
    def prose(part: str) -> str:
        return change_browser.paragraph_text_html(REFUSAL_HEADING.sub(r"### \1", part))

    def question(part: str) -> str:
        return pasted_image.render_words(part, lambda words: page_frame.render_code_blocks(words, prose))

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    content: list[str] = []
    detail = ""
    if (refused := update_registration.refused_command_text(text, refusal=True)) is not None:
        if refused.before.strip():
            content.append(question(refused.before))
        detail = page_frame.refused_command_detail(refused.command, tool=refused.tool)
        text = refused.after
    if text.strip():
        content.append(question(text))
    return LegacyRefusal('<div class="for-you-question">' + "".join(content) + '</div>', detail)


class RefusalChoice(NamedTuple):
    label: str
    control: str
    effect: str


class RefusalParts(NamedTuple):
    """Review and Studio place each effect in a different part of the card."""

    context: str
    choices: tuple[RefusalChoice, ...]
    detail: str


def refusal_parts(refusal: update_registration.RefusalCard, *,
                  receiver: page_frame.SendReceiver | None = None, answerable: bool = False,
                  targets: item_links.LinkTargets = item_links.NO_ITEM_TARGETS,
                  link_location: item_links.ItemLinkLocation = item_links.ItemLinkLocation.REVIEW_DIALOG) -> RefusalParts:
    """Render the context, the answer buttons, and the command detail of one refusal."""
    def link_prose(markup: str) -> str:
        return item_links.link_html(markup, targets, link_location)

    choices: list[RefusalChoice] = []
    for index, answer in enumerate(refusal.answers):
        style = ' class="primary"' if index == 0 else ''
        choice = f' data-refusal-answer="{html.escape(answer.label, quote=True)}"'
        if receiver is not None:
            control = page_frame.send_button(answer.label, receiver, f'name="outcome" value="answer"{style}{choice}')
        else:
            disabled = '' if answerable else ' disabled'
            control = f'<button type="button"{style}{choice}{disabled}>{html.escape(answer.label)}</button>'
        effect = link_prose(change_page.inline_html(answer.effect))
        choices.append(RefusalChoice(html.escape(answer.label), control, effect))
    note = update_registration.refusal_command_cut_note(refusal.omitted)
    cut = f'<p class="refusal-cut">{html.escape(note)}</p>' if note else ''
    context = link_prose(change_page.inline_html(refusal.context))
    # The permission check reason is raw check text, so it stays in the closed detail with the command.
    detail = page_frame.refused_command_detail(refusal.command, tool=refusal.tool,
                                               reason=change_page.inline_html(refusal.reason))
    return RefusalParts(context, tuple(choices), detail + cut)


def refusal_content(title: str, refusal: update_registration.RefusalCard, *, tools: str = '',
                    receiver: page_frame.SendReceiver | None = None, answerable: bool = False,
                    targets: item_links.LinkTargets = item_links.NO_ITEM_TARGETS,
                    link_location: item_links.ItemLinkLocation = item_links.ItemLinkLocation.REVIEW_DIALOG) -> str:
    """Render the shared refusal card in Review."""
    parts = refusal_parts(refusal, receiver=receiver, answerable=answerable, targets=targets, link_location=link_location)
    heading = item_links.link_html(html.escape(title), targets, link_location)
    answers = ''.join(f'<div>{choice.control}<p>{choice.effect}</p></div>' for choice in parts.choices)
    return (f'<div class="refusal-card"><h2>{heading}</h2><div class="refusal-context"><p>{parts.context}</p></div>'
            + f'<div class="refusal-answers">{answers}</div>'
            + f'<div class="refusal-footer">{parts.detail}{tools}</div></div>')


def waits_text(opened: datetime, today: datetime) -> str:
    """Say how long a request waits: minutes, then hours, then days."""
    minutes = max(0, int((today - opened).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes} min"
    hours = minutes // 60
    return f"{hours} h" if hours < 48 else f"{hours // 24} days"


def wait_value(moment: datetime | None, today: datetime) -> str:
    """Show the request age or state that the record has no time."""
    if moment is None:
        return "Not recorded"
    old = ' old-request' if today - moment >= for_you.OLD_REQUEST_AGE else ''
    return f'<span class="stop-waits{old}">{waits_text(moment, today)}</span>'


class StopKind(NamedTuple):
    """Name one kind of row that stops work, with the tone of its pill."""

    label: str
    tone: str


GO_KIND = StopKind("Waiting for your Go", "go")
REFUSED_KIND = StopKind("Refused action", "refused")
COMMAND_KIND = StopKind("Command for you", "command")
REBUILD_KIND = StopKind("Rebuild", "rebuild")
NO_ITEM = "No List item"


def stop_kind(row: ForYouRow) -> StopKind:
    if row.key.startswith("list-go/"):
        return GO_KIND
    if row.refusal is not None or row.key.startswith("question/"):
        return REFUSED_KIND
    return REBUILD_KIND if row.kind == "rebuild" else COMMAND_KIND


class StopRequester(NamedTuple):
    name: str
    fact: str


def stop_requester(chain: tuple[ActionRequesterName | str, ...], names: staff_names.StaffNames) -> StopRequester:
    """Show the owner and the requester roles."""
    parts = [html.escape(member) if isinstance(member, str)
             else f'{html.escape(member.kind.capitalize())} {names.html(member.id, member.name)}' for member in chain]
    owner = next(iter(chain), "")
    name = owner if isinstance(owner, str) else owner.name
    shown = html.escape(owner) if isinstance(owner, str) else names.html(owner.id, owner.name)
    description = '<p class="stop-chain">' + ' · '.join(parts) + '</p>'
    return StopRequester(name, f'<span class="stop-owner">{shown or "Not recorded"}</span>' + description)


def stop_row(*, title: str, kind: StopKind, reason: str, controls: str, number: str, requester: str,
             waits: str, stops: str, outcome_label: str, outcome: str, title_button: bool = False,
             action_facts: str = "", targets: item_links.LinkTargets = item_links.NO_ITEM_TARGETS) -> str:
    """Place the controls beside the facts. The title, stops and outcome label are plain text. The other texts contain HTML."""
    heading = item_links.link_html(html.escape(title), targets, item_links.ItemLinkLocation.REVIEW_DIALOG)
    if title_button:
        heading = f'<button type="button" data-wait-title>{heading}</button>'
    stops_text = item_links.link_html(html.escape(stops), targets, item_links.ItemLinkLocation.REVIEW_DIALOG)
    blocked = f'<dt>Stops</dt><dd>{stops_text}</dd>' if stops and stops != "Not recorded" else ''
    return ('<div class="stop-main"><div class="stop-heading">'
            + f'<h2>{heading}</h2><span class="stop-pill stop-{kind.tone}">{html.escape(kind.label)}</span></div>'
            + reason + controls + '</div><dl class="stop-facts">'
            + f'<dt>Item</dt><dd class="stop-number">{number}</dd><dt>Asked by</dt><dd>{requester}</dd>'
            + f'<dt>Waits</dt><dd>{waits}</dd>{blocked}<dt>{html.escape(outcome_label)}</dt><dd>{outcome}</dd>'
            + action_facts + '</dl>')


def _number(row: ForYouRow, targets: item_links.LinkTargets) -> str:
    if not isinstance(row.item, ActionListItem):
        return NO_ITEM
    label = f"#{row.item.number}"
    target = row.question_target or targets.target(row.item.number)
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
    return (f'<div class="stop-controls"><form method="post" action="{go_ledger.GO_PATH}" data-go-box-form="go">{fields}'
            + '<button type="submit" class="primary">Go</button></form>'
            + f'<form method="post" action="{go_ledger.GO_NO_PATH}" data-go-box-form="no">{fields}'
            + '<button type="submit" class="stop-refuse">No</button></form>'
            + question_link(row, label="Ask a question", control='ask') + '</div>')


def card(row: ForYouRow, *,
         names: staff_names.StaffNames | staff_names.NameReading = staff_names.NameReading.CURRENT,
         targets: item_links.LinkTargets = item_links.NO_ITEM_TARGETS,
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
    link = partial(item_links.link_html, links=targets, location=item_links.ItemLinkLocation.REVIEW_DIALOG)
    requester = stop_requester(row.requester_chain, names)
    kind = stop_kind(row)
    action_facts = ""
    outcome_label = "Then"
    outcome = f"{requester.name} continues its work" if requester.name else "Work continues"
    if kind == GO_KIND:
        outcome_label = "If Go"
        outcome = f"{row.requested_by} makes the change"
    if row.refusal is not None:
        if row.question_href:
            tools = (question_link(row, label='Ask a question', control='ask')
                     + question_link(row, label='Later', control='later') + close)
            status = '<p data-refusal-status role="status" hidden></p>'
        else:
            tools, status = close, delivery_status or question_link(row)
        parts = refusal_parts(row.refusal, answerable=bool(row.question_href), targets=targets)
        effects = ''.join(f'<p>{choice.label}: {choice.effect}</p>' for choice in parts.choices)
        reason = f'<p>{parts.context}</p>{effects}'
        answers = ''.join(choice.control for choice in parts.choices)
        group = f'<div class="stop-answers">{answers}</div>' if answers else ''
        controls = f'<div class="stop-controls">{group}{tools}</div>{parts.detail}{status}'
    elif go_fields:
        reason = link(f'<p>{html.escape(row.reason)}</p>') if row.reason else ''
        if (target := row.question_target) is not None:
            reason += unapplied_saves.note_html(target.keeper, f"L{target.number}")
        controls = go_controls(row, go_fields)
    elif row.is_question_card:
        legacy = _refusal_body(row.reason)
        reason = link(legacy.reason)
        controls = '<div class="stop-controls">' + (delivery_status or question_link(row)) + close + '</div>' + legacy.detail
    else:
        shared = action_details(row, names, zone)
        action_facts = shared.facts
        if shared.rebuild:
            details = shared.rebuild
        elif (decision := row.decision) is not None:
            sentences = (("You approve:", decision.approves), ("After you say go:", decision.after_go),
                         ("If you do nothing:", decision.if_nothing))
            details = '<div class="for-you-facts">' + "".join(
                f'<p><strong>{label}</strong> {html.escape(sentence)}</p>' for label, sentence in sentences) + '</div>'
        else:
            details = change_browser.question_paragraphs(row.reason)
        where = (f"Type this in the {row.tab} tab." if row.tab else row.card_kind.direction
                 or ("Run " + machine_location(row.machine) + (f" in {row.cwd}." if row.cwd else ".")))
        reason = link(details) + f'<p class="for-you-instruction">{html.escape(where)}</p>'
        if kind == REBUILD_KIND and row.completion == "automatic":
            outcome = "The row closes by itself"
        elif row.completion == "automatic" and not row.card_kind.check:
            outcome = "Automatic"
        else:
            outcome = row.card_kind.close_line(row.machine)
        controls = (page_frame.copy_code_block(row.command) + '<div class="stop-controls">'
                    + '<button type="button" class="button-outline" data-for-you-clear>Clear</button></div>')
        clear_attr = f' data-clear-id="{html.escape(row.clear_id, quote=True)}"'
    focus_attr = (f' data-list-item-focus="{html.escape(row.key, quote=True)}" tabindex="-1"'
                  if row.refusal is not None or row.is_question_card or isinstance(row.item, ActionListItem) else "")
    style = ' data-stop-refusal' if row.refusal is not None else ''
    if kind == COMMAND_KIND and any(isinstance(member, ActionRequesterName) for member in row.requester_chain):
        style += ' data-action-roles'
    # The question has its own List row, so the Studio counts the two rows once.
    if (question := row.question_target) is not None:
        style += f' data-list-key="{html.escape(f"{question.keeper}/L{question.number}", quote=True)}"'
    content = stop_row(title=row.title, kind=kind, reason=reason, controls=controls, number=_number(row, targets),
                       requester=requester.fact, waits=wait_value(moment, today), stops=row.waits,
                       outcome_label=outcome_label, outcome=html.escape(outcome), action_facts=action_facts, targets=targets)
    revision = hashlib.sha256((card_id + "\0" + content).encode()).hexdigest()
    attributes = (f' data-action="{html.escape(row.key, quote=True)}"' + style + clear_attr + focus_attr + delivery_attr
                  + f' data-card-revision="{revision}"')
    order = f' data-stop-at="{moment.timestamp()}"' if moment is not None else ''
    return f'<article class="stop-row"{attributes}{order}>{content}</article>'


def render(*, clear_token: str = "", snapshot: for_you.ForYouSnapshot | None = None,
           go_rows: Sequence[GoRow] = (), go_complete: bool = True, waiting: str = "") -> bytes:
    """Render the rows that stop work now. The Studio Needs me list reads them from this page."""
    started, read_at = time.perf_counter(), time.time()
    if snapshot is None:
        snapshot = for_you.read_for_console(include_card_details=True)
    return _render(snapshot, started, read_at, clear_token, go_rows, go_complete, waiting)


def unavailable() -> bytes:
    """Answer with no count, so the Studio shows that the rows could not be read."""
    started, read_at = time.perf_counter(), time.time()
    return _render(None, started, read_at)


def _render(snapshot: for_you.ForYouSnapshot | None, started: float, read_at: float, clear_token: str = "",
            go_rows: Sequence[GoRow] = (), go_complete: bool = True, waiting: str = "") -> bytes:
    count_attr, cards = f" {waiting}" if waiting else "", ""
    show_partial = False
    source_notice = ""
    if snapshot is not None:
        if isinstance(count := snapshot.count_with_current_stores(allow_partial=True), for_you.KnownOpenCount):
            if go_complete:
                count_attr += f' data-count="{count.value + len(go_rows)}"'
            open_count = snapshot.open_count
            if isinstance(open_count, for_you.PartialOpenCount):
                show_partial = open_count.affected_parts != (for_you.ForYouCountPart.REBUILD_COMPARISON,)
        if snapshot.refusals_complete:
            count_attr += ' data-refusal-read-complete'
        # A saved count cannot confirm which rows are still open.
        keep: list[str] = []
        if not go_complete:
            keep.append("list-go")
        if for_you.ForYouCountPart.ACTIONS in snapshot.unread_stores:
            keep.append("action")
        if for_you.ForYouCountPart.REBUILD_REQUESTS in snapshot.unread_stores:
            keep.append("rebuild")
        if keep:
            count_attr += f' data-keep-rows="{" ".join(keep)}"'
        go_fields = {go.row.key: go.fields for go in go_rows}
        rows = tuple(row for row in snapshot.open_rows if row.key.partition("/")[0] not in keep) + tuple(go.row for go in go_rows)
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
        if snapshot.unavailable:
            failures = dict.fromkeys(failure.label for failure in snapshot.unavailable)
            lines = (review_items.utf8_display(f"{source}: {for_you.READ_FAILURE}") for source in failures)
            source_notice = "\n".join(("Unavailable sources", *lines))
    body = (OPEN_NEEDS_ME + f'<div data-for-you-cards data-clear-token="{html.escape(clear_token, quote=True)}"{count_attr}>'
            + f'<p data-for-you-partial{"" if show_partial else " hidden"}>{PARTIAL_READ}</p>'
            + f'<p data-for-you-sources{"" if source_notice else " hidden"}>{html.escape(source_notice)}</p>'
            + cards + '</div>')
    return page_frame.complete_detail(page_frame.rendered(change_page.document(body, "For you"), started, read_at))


def stops_section() -> str:
    """Place the empty group of rows that stop work now. The Studio script reads the rows from PAGE_PATH."""
    return (f'<section class="stops-now" data-stops-now data-stops-path="{PAGE_PATH}" data-clear-path="{CLEAR_PATH}" '
            + f'data-card-path="{new_item_dialog.STUDIO_CARD_PATH}" aria-labelledby="stops-now-heading" hidden>'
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
.refusal-card :is(.refusal-answers button,.refusal-tools>button,.refusal-tools [data-later-toggle]){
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


REBUILD_STYLE = '''
.rebuild-why{padding:0;margin:0;list-style:none}
.rebuild-why li+li{margin-top:12px}
.rebuild-why li>span{white-space:pre-wrap;overflow-wrap:anywhere}
.rebuild-why small{display:block;margin-top:4px;font-size:12px;overflow-wrap:anywhere}
.rebuild-why small,.rebuild-secondary{color:var(--ink-3)}
'''

STOPS_STYLE = REFUSAL_STYLE + REBUILD_STYLE + '''
.stops-now{margin:0 0 16px;border:1px solid var(--line);border-radius:12px;background:var(--card);overflow:hidden}
.stops-now[hidden],.stops-now [hidden]{display:none}
.stops-group{margin:0;padding:11px 20px;font-size:13px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;color:var(--ink-3)}
.stops-now .stops-group{color:var(--error)}
.stops-now [data-for-you-sources]{white-space:pre-wrap;overflow-wrap:anywhere}
.stops-now>p,.stops-now>[data-for-you-unavailable]{margin:0;padding:8px 12px;color:var(--ink-2)}
.stops-now .for-you-notice{color:var(--warning,var(--ink))}
.stop-row{display:grid;grid-template-columns:minmax(0,1fr) 300px;gap:32px;padding:18px 20px 18px 18px;
 border-top:1px solid var(--line);border-left:4px solid var(--error);overflow-wrap:anywhere;
 background:color-mix(in srgb,var(--error) 5%,var(--card));font-size:15px;line-height:22px}
.stop-main,.stop-main>*{min-width:0}
.stop-heading,.stop-controls{display:flex;align-items:center;flex-wrap:wrap}
.stop-heading{gap:6px 12px;justify-content:space-between;align-items:flex-start}
.stop-heading h2{flex:1 1 9em;margin:0;font-size:17px;line-height:24px}
.stop-heading button{display:block;max-width:100%;height:auto;min-height:0;margin:0;padding:0;border:0;background:none;
 color:inherit;font:inherit;text-align:left;overflow-wrap:anywhere;white-space:normal;cursor:pointer}
.stop-row :is(button,a):focus-visible{outline:2px solid var(--accent);outline-offset:3px}
.stop-main p,.stop-main .for-you-question{margin:7px 0 0;color:var(--ink-2)}
.stop-main .for-you-notice{color:var(--error)}
.stop-main .unapplied-save{color:var(--ink-2);font-size:14px;line-height:21px}
.stop-pill{border-radius:6px;padding:2px 9px;font-size:12px;line-height:19px;font-weight:700;
 background:color-mix(in srgb,currentColor 16%,transparent)}
.stop-go,.stop-row a{color:var(--accent)}
.stop-refused{color:var(--error)}
.stop-command,.stop-waits.old-request{color:var(--warning)}
.stop-rebuild{color:var(--done,var(--ink))}
.stop-facts{display:grid;grid-template-columns:72px minmax(0,1fr);align-content:start;gap:5px 12px;
 margin:2px 0 0;font-size:14px;line-height:20px;color:var(--ink-2)}
.stop-facts dt{color:var(--ink-3)}
.stop-facts dd{margin:0}
.stop-facts .staff-name{white-space:normal}
.stop-row .stop-number a{font-size:inherit;font-weight:600}
.stop-row .stop-controls a{font:inherit}
.stop-chain{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%);margin:0}
[data-action-roles] .stop-owner{display:none}
[data-action-roles] .stop-chain{position:static;width:auto;height:auto;clip-path:none}
.stop-main:has(.stop-rebuild) h3{font:inherit;font-weight:600;margin:7px 0 4px}
.stop-main .rebuild-why li+li{margin-top:6px}
.stop-main .rebuild-why small{margin:0}
.stop-controls{gap:8px 16px;margin-top:14px}
.stop-controls form{margin:0}
.stop-answers{display:flex;max-width:100%;min-width:0;gap:12px}
.stop-answers button{min-width:0;overflow-wrap:anywhere}
.stop-answers:has(:nth-child(3)){flex-wrap:wrap}
.stop-answers:has(:nth-child(3)) button{flex:1 1 120px}
.stop-controls button{min-height:44px;max-width:100%;margin:0;padding:7px 16px;white-space:normal;
 border:1px solid color-mix(in srgb,var(--ink) 45%,var(--card));border-radius:8px;
 background:transparent;color:var(--ink);font:inherit;cursor:pointer}
.stop-controls button.primary{border-color:var(--filled-accent);background:var(--filled-accent);color:var(--filled-accent-ink)}
.stop-controls button.stop-refuse{color:var(--error);border-color:color-mix(in srgb,var(--error) 60%,var(--card))}
.stop-controls button:disabled{opacity:.65;cursor:default}
.stop-controls a,.stop-controls button[data-for-you-close]{display:inline-flex;align-items:center;min-height:44px;
 color:var(--accent);padding:0;border:0;text-decoration:underline;text-underline-offset:3px}
.stop-main>.code-block{margin:12px 0 0}
.stop-main>.code-block pre{margin:0;background:var(--bg);border:1px solid var(--line);border-radius:8px;
 white-space:pre-wrap;overflow-wrap:anywhere;padding:9px 46px 9px 14px;font:15px/22px ui-monospace,monospace}
.stop-main pre code{font:inherit;white-space:inherit;overflow-wrap:anywhere}
.stop-main [data-copy-code]{top:50%;transform:translateY(-50%)}
.stop-main .refusal-command{margin:6px 0 0}
.stop-main .refusal-command summary{max-width:100%;color:var(--ink-2)}
.for-you-question{display:grid;gap:6px;min-width:0}
.for-you-question h3{font-size:inherit;margin:4px 0 0}
.for-you-question ul{margin:0;padding-inline-start:24px;color:var(--ink-2)}
.for-you-facts{display:grid;gap:4px}
.for-you-facts strong,.for-you-question strong{color:var(--ink)}
@media(max-width:680px){
 .stop-row{grid-template-columns:minmax(0,1fr);gap:12px;padding:14px}
 .stop-controls{gap:4px 12px}
 .stop-answers{width:100%}
 .stop-answers button{flex:1 1 0}
 .stop-facts{row-gap:3px}
}
'''

# Studio sends each Go and No answer through this function.
GO_SCRIPT = r'''
function goDeliveryFailed(result){
 return result.send_failure && !result.delivery_unconfirmed && result.words_delivery!=='unconfirmed';
}
function goDeliveryNotice(result,message){
 return goDeliveryFailed(result) ?
  'Not sent: '+message : message;
}
// A request for the result of a send reads no answers.
function goStatusBody(data){
 const body=new URLSearchParams(data);
 body.set('delivery-mode','status');
 body.delete('answer_read');
 return body;
}
// The server answers after the save and before the send. Report only a send that fails.
async function followGoDelivery(path,data,check,notice,itemName,buttonName){
 const body=goStatusBody(data);
 body.set('delivery',check);
 try{
  let result;
  do{
   const response=await heldFetch(path,{method:'POST',body,keepalive:false,allowUndo:false,itemName,buttonName,
    requestTimeoutSeconds:listRequestSeconds()});
   if(!response.ok){notice('The sender has not confirmed delivery.',false);return;}
   result=await response.json();
  }while(result.words_delivery==='pending');
  if(result.send_failure) notice(goDeliveryNotice(result,result.send_failure),goDeliveryFailed(result));
 }catch{
  // The server continues the send and gives the alert when it fails.
 }
}
async function sendGoAnswer(path,data,hide,restore,notice,itemName,buttonName,onRequestId){
 hide();
 let response,result;
 try{
  response=await heldFetch(path,{method:'POST',body:data,allowUndo:false,itemName,buttonName,onRequestId,keepRefusal:true,
   requestTimeoutSeconds:listRequestSeconds()});
  result=await response.json();
  if(!response.ok) throw new Error(result.reason || 'HTTP '+response.status);
 }catch(error){
  // The server can still hold a send whose result it does not find, so a 404 proves no refusal.
  restore(error.message || String(error),Boolean(response && !response.ok && response.status<500 && response.status!==404));
  return;
 }
  if(result.applied===false) notice('Your '+result.action+' was not applied. '+result.reason);
  else if(result.delivery && !result.words_receipt) void followGoDelivery(path,data,result.delivery,notice,itemName,buttonName);
 return result;
}
'''

# The Studio runs this script inside its own script, so the rows use the Studio item dialog.
STOPS_SCRIPT = GO_SCRIPT + r'''
// List 3193: the things that stop work now show above the Needs me rows, oldest first.
function createStopsNow({section,openItem,itemKey=key=>key,itemRoot,dialog,seconds,changed,savedGo,readShown,followGo=(key,send)=>send(),enabled=true}){
 if(!enabled) return {section,count:()=>0,show:()=>0,ask(){},askEnded(){},placeSaved(){}};
 const cards=section.querySelector('[data-for-you-cards]');
 const notice=section.querySelector('[data-for-you-notice]');
 const sent=section.querySelector('[data-for-you-answer-sent]');
 const unavailable=section.querySelector('[data-for-you-unavailable]');
 const readError=unavailable.querySelector('[data-for-you-read-error]');
 const partial=unavailable.querySelector('[data-for-you-partial]');
 const sources=unavailable.querySelector('[data-for-you-sources]');
 const countLabel=section.querySelector('[data-stops-count]');
 const path=section.dataset.stopsPath,cardPath=section.dataset.cardPath;
 const pending=new Set(),cleared=new Set(),loadingFailures=new WeakSet();
 // The items that wait for the answer to a question of nate.
 // An item is 'sending', then 'saved' until the next good read.
 const asked=new Map();
 // The rows of these items that a good read could not read again.
 const answered=new WeakSet();
 let count=0,reading=null,applied=0;
 // The failed delivery that the notice shows: its text, and the request that reads its result again.
 let undelivered=null;
 const waitingPresses=createWaitingPresses({resolve:itemKey,changed:ended=>{
  drawCards();
  if(ended) void Promise.resolve(reading).then(refresh);
 }});
 /** Find the press that answers this row and waits. */
 function savedPress(card){
  if(!waitingPresses.any()) return;
  const {action,listKey,clearId}=card.dataset;
  const press=listKey && waitingPresses.find(itemKey(listKey),
   action.startsWith('list-go/') ? action.slice(action.lastIndexOf('/')+1) : action) ||
   clearId && (listKey && waitingPresses.find(itemKey(listKey),clearId) || waitingPresses.find('',clearId)) || undefined;
  // A press that is not saved brings its row back.
  return press?.failed || !held(card) ? press : undefined;
 }
 const savedSection=document.createElement('section'),savedCopies=new Map(),shownPresses=new Set();
 savedSection.className='saved-answers';
 savedSection.dataset.savedAnswers='';
 savedSection.innerHTML='<h2 class="stops-group">Your answers · <span data-saved-count></span> · not yet applied</h2>';
 // A saved row shows the item and the text. It has no button that can send again.
 function savedCopy(card,press){
  const copy=card.cloneNode(true);
  copy.hidden=false;
  for(const node of copy.querySelectorAll('.stop-controls,.stop-pill,[data-refusal-status],[data-go-failure]')) node.remove();
  for(const node of [copy,...copy.querySelectorAll('*')])
   for(const name of ['id','aria-labelledby','data-action','data-card-revision','data-clear-id','data-list-item-focus','data-list-key','tabindex'])
    node.removeAttribute(name);
  showSavedAnswer(copy,press,line=>copy.querySelector('.stop-main').append(line));
  return copy;
 }
 function drawSaved(rows){
  shownPresses.clear();
  const kept=new Set();
  rows.forEach(([card,press],index)=>{
   shownPresses.add(press.id);
   const key=card.dataset.action,version=card.dataset.cardRevision+' '+savedAnswerText(press);
   let saved=savedCopies.get(key);
   if(saved?.version!==version){
    saved?.copy.remove();
    saved={version,copy:savedCopy(card,press)};
    savedCopies.set(key,saved);
   }
   kept.add(key);
   const place=savedSection.children[index+1];
   if(place!==saved.copy) savedSection.insertBefore(saved.copy,place ?? null);
  });
  for(const [key,{copy}] of savedCopies) if(!kept.has(key)){copy.remove();savedCopies.delete(key);}
 }
 savedSection.addEventListener('click',event=>{
  const link=event.target.closest('a[data-review-item-link],a[data-list-linked-card]');
  if(!link || event.button!==0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  event.stopPropagation();
  openItem(link);
 });
 function drawUnavailable(){
  unavailable.hidden=readError.hidden && sources.hidden && partial.hidden;
 }
 // Hide the row during the save. Keep it open if the action did not apply.
 function held(card){
  const id=card.dataset.clearId;
  return pending.has(card.dataset.action) || cleared.has(card.dataset.action) || card.dataset.refusalDelivery==='sending' ||
   asked.has(itemKey(card.dataset.listKey)) || answered.has(card) ||
   (id!==undefined && (pending.has(id) || cleared.has(id)));
 }
 function drawCards(){
  const rows=[...cards.querySelectorAll('[data-action]')];
  const heldRows=rows.filter(held).length;
  count=rows.filter(card=>!held(card) && !savedPress(card)).length;
  const questions=rows.filter(card=>card.dataset.listKey && !card.dataset.action.startsWith('list-go/'));
  changed({held:heldRows,questions:questions.map(card=>card.dataset.listKey)});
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
 function apply(fresh,started){
  waitingPresses.read(fresh?.dataset.waitingPresses,started);
  const unread=new Set(fresh?.dataset.keepRows?.split(' '));
  const refusalsComplete=fresh?.hasAttribute('data-refusal-read-complete');
  const button=document.activeElement;
  const focused=button?.matches('[data-copy-code]') && cards.contains(button) && button.closest('[data-action]')?.dataset.action;
  const old=new Map([...cards.querySelectorAll('[data-action]')].map(node=>[node.dataset.action,node]));
  const next=[...(fresh?.querySelectorAll('[data-action]') ?? [])].map(node=>{
   const previous=old.get(node.dataset.action);
   old.delete(node.dataset.action);
   if(previous && (pending.has(previous.dataset.action) || previous.dataset.cardRevision===node.dataset.cardRevision)){
    answered.delete(previous);
    return previous;
   }
   const failure=previous?.querySelector('[data-go-failure]');
   if(failure) node.querySelector('.stop-main').append(failure);
   previous?.replaceWith(node);
   return node;
  });
  const kept=[];
  for(const node of old.values()){
   const hasDelivery=node.hasAttribute('data-refusal-delivery');
   // A failed read keeps the rows. A read without them removes them.
   if(!fresh || unread.has(node.dataset.action.split('/')[0]) ||
      pending.has(node.dataset.action) || (hasDelivery && !refusalsComplete)) kept.push(node);
   else{
    if(hasDelivery) sent.hidden=false;
    node.remove();
   }
  }
  next.push(...kept);
  if(unread.size) next.sort((a,b)=>Number(a.dataset.stopAt ?? Infinity)-Number(b.dataset.stopAt ?? Infinity));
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
  // A kept row comes from an older read, so it stays away. A new request of the item shows.
  if(fresh) for(const [key,state] of asked){
   if(state!=='saved') continue;
   for(const node of kept) if(itemKey(node.dataset.listKey)===key) answered.add(node);
   asked.delete(key);
  }
  drawCards();
  if(fresh) for(const status of cards.querySelectorAll('[data-refusal-failure]')) void readFailure(status);
 }
 // The server sends a failed answer again, so remove its text after it arrives. Keep each other message.
 async function clearDelivered(){
  const failure=undelivered;
  if(!failure || notice.hidden || notice.textContent!==failure.text) return;
  undelivered=null;
  let response,result;
  try{
   // This read is no press of nate, so it does not go through the save outbox.
   response=await fetch(failure.path,{method:'POST',body:failure.body,signal:AbortSignal.timeout(pageRequestSeconds()*1000)});
   result=await response.json();
  }catch{
   // The next refresh reads the result again.
  }
  // The server refuses each later read too, so the text stays.
  if(response?.status===400) return;
  if(result?.words_delivery!=='delivered') undelivered ??= failure;
  else if(!undelivered && notice.textContent===failure.text){
   notice.hidden=true;notice.textContent='';drawCards();
  }
 }
 function refresh(){
  reading ??= (async()=>{
   const started=performance.now();
   void clearDelivered();
   try{
    const response=await fetch(path,{cache:'no-store',signal:AbortSignal.timeout(pageRequestSeconds()*1000)});
    if(!response.ok) throw new Error('The actions could not be read.');
    const page=new DOMParser().parseFromString(await readCompleteDetail(response,'The actions could not be read.'),'text/html');
    const fresh=page.querySelector('[data-for-you-cards]');
    if(!fresh) throw new Error('The page has no action list.');
    apply(fresh,started);
   }catch{
    apply(null,started);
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
    keepRefusal:closing && {item:card.dataset.listKey},
    itemName:title,buttonName:button.textContent.trim(),requestTimeoutSeconds:pageRequestSeconds(),undoText:closing ? 'Closed.' : 'Cleared.',
   },null);
   if(!response.ok){
    const reply=await response.json().catch(()=>null);
    throw new Error(reply?.reason || (closing ? 'The close failed.' : 'The clear failed.'));
   }
   const reply=await response.json().catch(()=>null);
   if(reply?.applied===false) return;
   if(closing) showMovedItem(reply);
   cleared.add(id);
   void refresh();
  }catch(error){
   if(!(error instanceof SendUndone)){
    notice.textContent=(closing ? 'Could not close ' : 'Could not clear ')+title+'. '+error.message;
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
  const query=new URLSearchParams({body:key,item});
  pending.add(key);
  sent.hidden=true;
  buttons.forEach(choice=>choice.disabled=true);
  drawCards();
  let saved=false;
  try{
   const signal=()=>AbortSignal.timeout(pageRequestSeconds()*1000);
   const response=await readReviewPage(cardPath+'?'+query,{cache:'no-store',signal:signal()},signal);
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
   const answer=await heldFetch(cardPath,{method:'POST',body:data,hasWords:false,headers:{'X-Review-Delivery-Result':'studio-answer'},
    itemName:card.querySelector('h2').textContent,buttonName:button.textContent.trim(),requestTimeoutSeconds:pageRequestSeconds()},null);
   const result=await answer.json().catch(()=>null);
   if(!answer.ok) throw new Error(result?.reason || 'The answer failed.');
   if(result?.applied===false){void refresh();return;}
   if(!result?.words_saved) throw new Error('Could not confirm that the answer saved.');
   saved=true;
   showMovedItem(result);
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
 // Later opens the question item, then presses the same control in it.
 function openLater(link){
  const key=link.closest('[data-action]').dataset.action;
  const control='[data-studio-question-card="'+CSS.escape(key)+'"] [data-later-toggle]';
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
  const endRead=card.dataset.listKey ? readShown(data,card.dataset.listKey) : undefined;
  const send=onRequestId=>sendGoAnswer(form.action,data,()=>{
   card.querySelector('[data-go-failure]')?.remove();
   pending.add(key);
   drawCards();
  },reason=>{
   const failure=document.createElement('p');
   failure.dataset.goFailure='';
   failure.className='for-you-notice';
   failure.setAttribute('role','alert');
   card.querySelector('.stop-main').append(failure);
   report(failure,'Not sent: '+reason);
  },(message,failed)=>{
   report(notice,failed ? message+' Your answer is saved and waits. You do not need to do anything.' : message);
   // An answer that did not apply has no delivery.
   undelivered=failed===undefined ? null : {text:notice.textContent,path:form.action,body:goStatusBody(data)};
   drawCards();
  },card.querySelector('h2').textContent,form.querySelector('button').textContent,onRequestId);
  const result=await (endRead ? followGo(card.dataset.listKey,send) : send());
  pending.delete(key);
  if(result && result.applied!==false){
   cleared.add(key);
   if(card.dataset.listKey) savedGo(card.dataset.listKey,result);
  }
  endRead?.(result,Boolean(result) && result.applied!==false);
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
   openLater(control);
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
  showsPress:id=>shownPresses.has(id),
  show(shown,matches){
   let visible=0;
   const saved=[];
   for(const card of cards.querySelectorAll('[data-action]')){
    const press=savedPress(card),match=(press || !held(card)) && matches(card.dataset.listKey,!press);
    card.hidden=!match || Boolean(press);
    if(!card.hidden) visible++;
    if(match && press) saved.push([card,press]);
   }
   drawSaved(shown ? saved : []);
   countLabel.textContent=String(visible);
   section.hidden=!shown || (!visible && unavailable.hidden && notice.hidden && sent.hidden);
   return visible;
  },
  /** Put the saved answers before the first saved item, or after the table if no item shows. */
  placeSaved(items,cell,table){
   const total=savedCopies.size+items;
   if(!total){savedSection.remove();return;}
   savedSection.querySelector('[data-saved-count]').textContent=String(total);
   if(cell){if(cell.firstChild!==savedSection) cell.prepend(savedSection);}
   else if(table.nextSibling!==savedSection) table.after(savedSection);
  },
  /** Take the rows of an item away while nate sends a question about it. */
  ask(key){
   asked.set(key,'sending');
   drawCards();
  },
  /** Bring the rows back, or keep them away until a complete read has the saved question. */
  async askEnded(key,saved){
   if(!asked.has(key)) return;
   const shown=[...cards.querySelectorAll('[data-list-key]')].some(card=>itemKey(card.dataset.listKey)===key);
   if(saved && shown){
    // A read that started before the save does not have the question.
    await reading;
    asked.set(key,'saved');
    void refresh();
    return;
   }
   asked.delete(key);
   drawCards();
  },
 };
}
'''
