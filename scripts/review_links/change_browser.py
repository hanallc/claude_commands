"""Prepare every change once, with staff tabs and local browser navigation."""
# pyright: reportImportCycles=false
from __future__ import annotations

import hashlib
import hmac
import html
import json
import re
import secrets
import shlex
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from importlib import import_module
from pathlib import Path
from typing import Literal, cast
from urllib.parse import parse_qs, urlencode, urlsplit

from scripts.lib import conf, urgency
from scripts.lib.user_zone import shown_time, user_zone
from scripts.production import change_review, change_routing, item_changes, list_exchange, next_item, staff, update_registration
from scripts.production.update_registration import question_relay as question_relay
from scripts.production.production_doc import Production, Refusal as ProductionRefusal
from scripts.production.issues import source_paths
from scripts.production.change_routing import UnavailableProduction
from scripts.rebuild import need
from scripts.review_links import change_page, console, item_links, new_item_dialog, page_frame, page_version, question_record, review_events
from scripts.review_links import pasted_image, review_items, review_save_bug, review_submissions, staff_names
from scripts.review_links.change_page import ReviewBrowser as ReviewBrowser
from scripts.statusline import rebuild_row

MANIFEST = change_page.BROWSER_MANIFEST
FOLDER = "/(" + change_page.CONSOLE_FOLDER + "|[a-z0-9]{6})"
_NO_FOLLOWUP_DELIVERY = change_page.NoDelivery()


@dataclass(frozen=True)
class WaitingChange:
    key: str
    tab: str
    page: change_page.AssignedReviewPage | UnavailableProduction
    row: dict[str, str]
    slots: change_page.DeliverySlots = change_page.DeliverySlots(change_page.NoDelivery(), change_page.NoDelivery())
    anomaly: str = ""
    failed: bool = False

    @property
    def question(self) -> change_page.NoQuestion | change_page.OpenQuestion | change_page.AnsweredQuestion:
        return self.slots.question

    @property
    def waiting(self) -> bool:
        return self.slots.waits_for_user(bool(self.row.get("Verdict")))


@dataclass(frozen=True)
class WaitingQuestion:
    """A filed question stays in its owning production's review tab."""

    key: str
    tab: str
    record: update_registration.QuestionRecord
    production: Path | staff.StaffRow | update_registration.QuestionOwnerUnavailable
    owner: staff.StaffId
    asker: str


def question_key(record: update_registration.QuestionRecord) -> str:
    if "review_submission" in record.item:
        return update_registration.open_item_key(record)
    return update_registration.staff_question_source_key(record)


def question_order(questions: list[WaitingQuestion]) -> list[WaitingQuestion]:
    """Order the questions as /next orders them: by urgency and age, and a skipped question last."""
    entries = [update_registration.question_entry(question.owner, question.record.item, question.record.path)
               for question in questions]
    by_key = {entry.key: question for entry, question in zip(entries, questions)}
    ended: dict[str, datetime] = {}
    for owner in {question.owner for question in questions}:
        ended |= urgency.ended(update_registration.question_queue_name(owner))
    return [by_key[entry.key] for entry in urgency.order(entries, "", urgency.URGENT, ended)]


@dataclass(frozen=True)
class PreparedReviews:
    changes: tuple[WaitingChange, ...]
    queues: dict[str, change_review.ChangeQueue]
    orders: dict[str, tuple[str, ...]]
    questions: tuple[WaitingQuestion, ...]
    question_tabs: tuple[str, ...]
    record: staff.StaffSnapshot
    notices: tuple[str, ...] = ()


def page_at(root: Path, path: str) -> ReviewBrowser:
    match = re.fullmatch(FOLDER + r"/changes\.html", urlsplit(path).path)
    if match is None:
        raise FileNotFoundError("not a change browser")
    token, initial = browser_manifest(browser_folder(root, match[1]))
    kinds = parse_qs(urlsplit(path).query).get("type", ["changes"])
    match kinds:
        case ["changes"]:
            return ReviewBrowser(token, initial, "changes")
        case ["questions"]:
            return ReviewBrowser(token, initial, "questions")
        case _:
            raise ValueError("type must be changes or questions")


def waiting_changes(request: console.NewsRequest) -> frozenset[str]:
    """Name the changes that wait for the user, for the console's new mark."""
    return frozenset(item.key for item in request.shared(console_reviews).changes if item.waiting)


def waiting_questions(request: console.NewsRequest) -> frozenset[str]:
    """Name the questions that wait for the user, for the console's new mark."""
    return frozenset(item.key for item in request.shared(console_reviews).questions)


def console_reviews(root: Path) -> PreparedReviews:
    """Read the change lists and questions once for the console's news request."""
    token, initial = browser_manifest(change_page.console_folder(root))
    return prepare(ReviewBrowser(token, initial), change_page.DeliveryStatus(root))


def rebuilds_at(root: Path, path: str) -> None:
    """Accept the rebuild needs path only beside a published browser."""
    match = re.fullmatch(FOLDER + "/" + re.escape(change_page.REBUILDS_NAME), urlsplit(path).path)
    if match is None:
        raise FileNotFoundError("not a rebuild page")
    _ = browser_manifest(browser_folder(root, match[1]))


def browser_folder(root: Path, name: str) -> Path:
    """Give the fixed console folder, or an older browser snapshot that still accepts answers."""
    return change_page.console_folder(root) if name == change_page.CONSOLE_FOLDER else root / name


def browser_manifest(folder: Path) -> tuple[str, str]:
    manifest = folder / MANIFEST
    if folder.is_symlink() or manifest.is_symlink():
        raise ValueError("not a regular browser manifest")
    value = cast(object, json.loads(manifest.read_text(encoding="utf-8")))
    if not isinstance(value, dict):
        raise ValueError("invalid browser manifest")
    fields = cast(dict[str, object], value)
    token, initial = fields.get("token"), fields.get("initial")
    if not isinstance(token, str) or not token or not isinstance(initial, str):
        raise ValueError("invalid browser manifest")
    return token, initial



def row_token(browser: ReviewBrowser, key: str) -> str:
    return hmac.new(browser.token.encode(), key.encode(), hashlib.sha256).hexdigest()


def change_orders(grouped: dict[str, list[WaitingChange]], source: change_review.PreparedChangeLists, first_root: str
                  ) -> tuple[dict[str, change_review.ChangeQueue], dict[str, tuple[str, ...]]]:
    """Use each /next queue in turn for All and each showrunner's queue for its view.

    first_root is the staff ID of the top-level showrunner whose changes come first in All.
    """
    routing = source.routing
    waiting = {item.key: item for items in grouped.values() for item in items if item.waiting}
    queues: dict[str, change_review.ChangeQueue] = {}
    orders: dict[str, tuple[str, ...]] = {}
    roots: dict[str, tuple[Path, next_item.Queue, staff.StaffId]] = {}
    for tab in sorted(grouped):
        runner = routing.runners_by_name.get(tab)
        doc = routing.production(tab) if runner is not None else None
        if runner is None or doc is None:
            queues[tab] = change_review.ChangeQueue("", [])
            orders[tab] = tuple(item.key for item in grouped[tab] if item.waiting)
            continue
        path = change_review.scope_list(doc, prepared=source)
        queue = change_review.change_queue(path, doc, prepared=source)
        queues[tab] = queue
        prefix = path.stem.removeprefix(change_review.PREFIX) + "/"
        ordered = urgency.queue_order(next_item.change_queue(doc, prepared=queue).entries, queue.name)
        orders[tab] = tuple(key for entry in ordered
                            if (key := entry.key if "/" in entry.key else prefix + entry.key) in waiting
                            and waiting[key].tab == tab)
        if not isinstance(runner.parent, staff.ReportsTo) or runner.parent.id not in routing.runners:
            roots[runner.name] = (path, next_item.change_queue(doc, below=True, prepared=source), runner.id)
    all_keys: dict[str, None] = {}
    for name in sorted(roots, key=lambda name: (roots[name][2] != first_root, name)):
        path, queue, _ = roots[name]
        prefix = path.stem.removeprefix(change_review.PREFIX) + "/"
        for entry in urgency.queue_order(queue.entries, queue.name):
            key = entry.key if "/" in entry.key else prefix + entry.key
            if key in waiting:
                all_keys[key] = None
    orders[""] = tuple(all_keys) + tuple(key for key in waiting if key not in all_keys)
    queues = dict(sorted(queues.items(), key=lambda item: (not any(change.waiting for change in grouped[item[0]]), item[0])))
    return queues, orders


@item_changes.session
def prepare(browser: ReviewBrowser, status: change_page.DeliveryStatus, *,
            settings: conf.ConfigRead | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT) -> PreparedReviews:
    if isinstance(settings, conf.UseConfiguredValue):
        settings = conf.read("review_links")
    delivery = status.read_view()
    sources = review_items.ReviewSourceStamps(review_save_bug.file_source_failure, recover_failures=True)
    folder = change_review.lists_directory()
    snapshots: dict[Path, change_review.ReviewListSnapshot] = {}
    with review_items.guard_source(folder, sources, reports_load=True):
        paths = source_paths(folder, change_review.PREFIX + '*.md', sources=sources)
        for path in dict.fromkeys([*paths, *item_changes.paths(folder)]):
            with review_items.guard_source(path, sources, reports_load=True):
                snapshots[path] = review_items.read_change_list(path, sources)
    routing = change_page.list_routing(snapshots)
    grouped: dict[str, list[WaitingChange]] = {path.stem.removeprefix(change_review.PREFIX): [] for path in snapshots}
    grouped.update({runner.name: [] for runner in routing.runners.values()})
    for path, snapshot in snapshots.items():
        fallback = path.stem.removeprefix(change_review.PREFIX)
        for row in snapshot.pending:
            assignment = routing.owner_and_production(path, row)
            owner = assignment.owner
            tab = owner.tab
            key = item_changes.qualified(fallback, row["#"])
            doc = assignment.production
            page = (change_page.AssignedReviewPage(path, doc, (row["#"],), row_token(browser, key), owner)
                    if isinstance(doc, Path) else doc)
            target = change_page.ReviewPage(path, path, (row["#"],), "")
            with review_items.guard_source(status.path(target, row["#"]), sources, entry=row["#"], reports_load=True):
                slots = delivery.slots(target, row["#"], sources=sources)
                grouped.setdefault(tab, []).append(WaitingChange(
                    key, tab, page, row, slots,
                    owner.note if isinstance(owner, change_routing.UnroutedChange) else "",
                    change_page.review_question_failed(status, target, row["#"], slots.question)))
    queues, orders = change_orders(grouped, change_review.PreparedChangeLists(snapshots, routing),
                                  settings.text("changes_first_root"))
    by_key = {item.key: item for items in grouped.values() for item in items}
    changes = [by_key[key] for key in orders[""]]
    changes.extend(item for item in by_key.values() if not item.waiting)
    questions: list[WaitingQuestion] = []
    items = review_items.question_items(routing.record, tuple(routing.document_lines), zone=user_zone(), sources=sources,
                                        states=(review_items.ReviewState.OPEN, review_items.ReviewState.WAITING),
                                        kinds=(review_items.ReviewType.QUESTION,),
                                        document_lines=routing.document_lines)
    for item in items:
        source = item.source
        if not isinstance(source, (review_items.QuestionSource, review_items.UnownedQuestionSource)):
            continue
        question = source.record
        if question.status != "open":
            continue
        if (pending := question.item.get("followup")) is not None:
            if update_registration.list_question_path(question.path):
                continue
            from scripts.review_links.answer_sources import saved_question_conversation
            conversation = saved_question_conversation(question, sources)
            if conversation is None:
                continue
            ask = next((message for message in reversed(conversation.messages)
                        if message.recipient is not None and message.id not in conversation.cancelled
                        and message.action is list_exchange.ConversationAction.ASK), None)
            if ask is None or ask.words != pending["text"] or (reply := conversation.replies().get(ask.id)) is None:
                continue
            question = replace(question, item=question.item.copy())
            update_registration.answer_followup(question.item, reply.words)
        owner = routing.record.by_id(question.owner)
        scope: Path | staff.StaffRow | update_registration.QuestionOwnerUnavailable
        if owner is not None and owner.kind == "producer":
            scope = owner
        elif owner is not None and (document := routing.production(owner.name)) is not None:
            scope = document
        else:
            scope = update_registration.QuestionOwnerUnavailable(question.path)
        questions.append(WaitingQuestion(question_key(question),
            owner.name if owner is not None and not isinstance(scope, update_registration.QuestionOwnerUnavailable)
            else "unrouted", question, scope, question.owner,
            change_page.source_name(routing.record, question.asker)))
    questions = question_order(questions)
    question_tabs = tuple(sorted(set(queues) | {item.tab for item in questions},
                                 key=lambda tab: (not any(item.tab == tab for item in questions), tab)))
    return PreparedReviews(tuple(changes), queues, orders, tuple(questions), question_tabs, routing.record,
                           tuple(sources.notices.values()))


def receiver_names(members: staff.StaffSnapshot, recipients: tuple[staff.StaffId, ...]) -> page_frame.SendReceiver:
    """Name the complete route when the staff snapshot has every receiver."""
    names: list[str] = []
    for recipient in recipients:
        member = members.by_id(recipient)
        if member is None or not member.name.strip():
            return page_frame.SendWithoutName.UNAVAILABLE
        names.append(member.name)
    return page_frame.SendTo(" and ".join(names)) if names else page_frame.SendWithoutName.UNAVAILABLE


def verdict_receivers(owner: change_routing.ChangeOwner, members: staff.StaffSnapshot) -> dict[str, page_frame.SendReceiver]:
    """Resolve the receiver for each verdict."""
    labels: dict[str, page_frame.SendReceiver] = {}
    for action, verdict in (("works", "works"), ("works-with-words", "works: words"), ("not works", "not works")):
        recipients = change_page.verdict_recipients(owner, verdict)
        labels[action] = (receiver_names(members, tuple(reversed(recipients))) if recipients
                          else page_frame.SendWithoutName.SAVE_ONLY)
    return labels


def action_receiver(receivers: Mapping[str, page_frame.SendReceiver], outcome: str,
                    words: str) -> page_frame.SendReceiver:
    route = outcome + "-with-words"
    action = route if words.strip() and route in receivers else outcome
    return receivers.get(action, page_frame.SendWithoutName.UNAVAILABLE)


def receiver_field(receiver: page_frame.SendReceiver) -> str:
    return receiver.name if isinstance(receiver, page_frame.SendTo) else ""


def change_receivers(owner: change_routing.ChangeOwner,
                     members: staff.StaffSnapshot) -> dict[str, page_frame.SendReceiver]:
    handoff = receiver_names(members, owner.showrunner_recipients)
    return {**dict.fromkeys(change_page.CHANGE_HANDOFFS, handoff), **verdict_receivers(owner, members)}


def change_receiver_controls(receivers: Mapping[str, page_frame.SendReceiver]) -> str:
    """Supply receiver names for the legacy change form."""
    return ''.join(
        f'<template data-change-receiver="{action}"'
        + page_frame.send_control('', receiver, show_receiver=True).attributes + '></template>'
        for action, receiver in receivers.items())


def section(change: WaitingChange, feedback_rows: int, members: staff.StaffSnapshot | None = None, *,
            names: staff_names.StaffNames | None = None) -> str:
    page, row = change.page, change.row
    shown = change_page.item_number(row) or row.get('Change', '')
    anomaly = f"<p>{html.escape(change.anomaly)}</p>" if change.anomaly else ""
    showrunner = (names.showrunner_kind(page.owner.showrunner_recipients)
                  if names is not None and isinstance(page, change_page.AssignedReviewPage) else "showrunner")
    question = change_page.question_html(change.question, failed=change.failed, names=names, showrunner=showrunner)
    attributes = (f'hidden data-type="changes" data-key="{html.escape(change.key)}" '
                  + f'data-shown="{html.escape(shown)}" data-tab="{html.escape(change.tab)}" '
                  + f'data-pending="{str(change.waiting).lower()}"')
    if isinstance(page, UnavailableProduction):
        content = f'''<h1>{html.escape(row.get('Change', ''))}</h1>
<h2>Proof</h2>{change_page.review_html(row.get(change_review.CHECK, ''))}
{anomaly}{question}<p>{html.escape(page.reason)}</p>
{change_page.change_details(row)}'''
    else:
        retry = change.failed and not change.slots.validation_requested and not row.get("Verdict")
        form = change_page.answer_form(page, change_page.AnswerNotice(row["#"]), feedback_rows, ask_only=retry).replace(
            '<form method="post">', f'<form method="post" action="{change_page.PAGE_NAME}">') if change.waiting or retry else ""
        form = form.replace(
            '<textarea ', f'<textarea {pasted_image.ATTRIBUTE}="change-{html.escape(change.key)}" ', 1).replace(
            '</textarea>', '</textarea>' + page_frame.SAVE_WAIT, 1)
        controls = ""
        if members is not None and form:
            controls = change_receiver_controls(change_receivers(page.owner, members))
        content = f'''<h1>{html.escape(row.get('Change', ''))}</h1>
<h2>{'Proof' if row.get(change_review.KIND) == 'Read only' else 'How to check'}</h2>
{change_page.review_html(row.get(change_review.CHECK, ''))}
{anomaly}{question}<p role="status" data-save-state hidden></p>{controls}{form}
{change_page.change_details(row, validating=change.slots.validation_requested)}'''
    return f'<section {attributes}>' + change_page.change_content(row, content) + '</section>'


# A question stored as one text marks its parts inline: numbered items, then "Choices:" and "Recommended:".
CHOICES_MARK = re.compile(r"(?:^|(?<=\s))Choices:\s")
RECOMMEND_MARK = re.compile(r"(?:^|(?<=\s))Recommended:\s")
ITEM_MARKS = (re.compile(r"(?<![\w(])(\d+)\)\s"), re.compile(r"\((\d+)\)\s"), re.compile(r"(?<![\w.])(\d+)\.\s"),
              re.compile(r"\(([a-z])\)\s"))
SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")
BLANK_LINE = re.compile(r"\n\s*\n")
CHOICE_LABEL_PATTERN = r'''(?:'[^'\n]+'|"[^"\n]+"|[^'"\n:.!?;]{1,60}?)(?:\s+\(recommended\))?:\s+'''
CHOICE_LABEL = re.compile(CHOICE_LABEL_PATTERN, re.IGNORECASE)
INLINE_CHOICE = re.compile(r"(?:^|(?<=[.!?;])\s+)" + CHOICE_LABEL_PATTERN, re.IGNORECASE)


def split_at(text: str, mark: re.Pattern[str]) -> tuple[str, str]:
    blocks = list(page_frame.CODE_BLOCK.finditer(text))
    found = next((match for match in mark.finditer(text)
                  if not any(block.start() <= match.start() < block.end() for block in blocks)), None)
    return (text, "") if found is None else (text[:found.start()].strip(), text[found.end():].strip())


def numbered_run(text: str) -> tuple[str, list[str], str]:
    """Split the text at its first run of two or more items marked 1) 2), 1. 2., (1) (2) or (a) (b).

    Return the text before the run, the items and the text after a blank line in the last item."""
    best: list[re.Match[str]] = []
    code_blocks = list(page_frame.CODE_BLOCK.finditer(text))
    for style in ITEM_MARKS:
        run: list[re.Match[str]] = []
        for mark in style.finditer(text):
            if any(block.start() <= mark.start() < block.end() for block in code_blocks):
                continue
            value = mark[1]
            if not run and value in ("1", "a"):
                run.append(mark)
            elif run and value == (str(int(run[-1][1]) + 1) if value.isdigit() else chr(ord(run[-1][1]) + 1)):
                run.append(mark)
        if len(run) >= 2 and (not best or run[0].start() < best[0].start()):
            best = run
    if not best:
        return text, [], ""
    ends = [mark.start() for mark in best[1:]] + [len(text)]
    items = [text[mark.end():end].strip() for mark, end in zip(best, ends)]
    last = items[-1]
    blocks = list(page_frame.CODE_BLOCK.finditer(last))
    block_ends = {block.end() for block in blocks}
    trailing = ""
    for blank in BLANK_LINE.finditer(last):
        if any(block.start() <= blank.start() < block.end()
               or block.start() == blank.end()
               and (blank.start() in block_ends or last[:blank.start()].rstrip().endswith(":")) for block in blocks):
            continue
        items[-1], trailing = last[:blank.start()], last[blank.end():]
        break
    return text[:best[0].start()].strip(), [item.rstrip(";,").strip() for item in items], trailing


def item_html(entry: str) -> str:
    """Show code blocks alone or after an item's text that ends with a colon."""
    if blocks := page_frame.code_block_run(entry.strip()):
        return "".join(page_frame.code_block_html(block) for block in blocks)
    for block in page_frame.CODE_BLOCK.finditer(entry):
        before, after = entry[:block.start()].rstrip(), entry[block.end():].strip()
        if before.endswith(":"):
            return item_html(before) + item_html(block[0]) + (item_html(after) if after else "")
    return "<br>".join(change_page.inline_html(line) for line in entry.splitlines())


def item_list(items: list[str], link: Callable[[str], str] = str) -> str:
    entries: list[str] = []
    accepts_code = False
    for entry in items:
        if accepts_code and page_frame.code_block_run(entry.strip()):
            entries[-1] += "\n" + entry
        else:
            entries.append(entry)
            accepts_code = entry.rstrip().endswith(":")
    return '<h2>Items</h2><ol class="question-items">' + "".join(f"<li>{link(item_html(entry))}</li>" for entry in entries) + "</ol>"


def choice_list(choices: list[str], link: Callable[[str], str]) -> str:
    """Show the choices as a list of radio items; a choice fills the answer box."""
    options = "".join(f'<label><input type="radio" name="choice" value="{html.escape(choice, quote=True)}">'
                      + f'<span>{link(change_page.inline_html(choice))}</span></label>' for choice in choices)
    return f'<fieldset class="question-choices"><legend>Choices</legend>{options}</fieldset>' if options else ""


def followup_sections(item: update_registration.OutstandingItem, link: Callable[[str], str] = str) -> str:
    """Show each follow-up the user sent and the asker's reply."""
    return "".join('<h2>Follow-up</h2>' + link(pasted_image.render_joined_words(
                       each["followup"], lambda words: change_page.review_text_html(words, inline=True)))
                   + '<h2>Reply</h2>' + link(answer_html(each["reply"]))
                   for each in item.get("followups", []))


def answer_html(text: str) -> str:
    """Show a showrunner reply or answer with copy buttons for code blocks."""
    return question_paragraphs(text)


def question_text(item: update_registration.OutstandingItem) -> tuple[str, str]:
    """Separate the question sentence from its context without repeating the title."""
    text = item.get("reviewed", item.get("question", item["text"])).strip()
    if "reviewed" in item:
        title, _, context = text.partition("\n")
        if "?" in title:
            return title.strip(), context.strip()
        first = SENTENCE_END.split(title, maxsplit=1)
        return first[0], "\n\n".join(part for part in (*first[1:], context.strip()) if part)
    if "permission_refusals" in item:
        lead, _, context = text.partition("\n")
        return lead.strip(), context.strip("\r\n")
    question = SENTENCE_END.split(text[:text.index("?") + 1])[-1] if "?" in text else ""
    if question:
        before, _, after = text.partition(question)
        return question.strip(), (before.strip() + "\n\n" + after.strip()).strip()
    title, _, context = text.partition("\n")
    first = SENTENCE_END.split(title, maxsplit=1)
    return first[0], "\n\n".join(part for part in (*first[1:], context.strip()) if part)


def question_paragraphs(text: str) -> str:
    """Show question paragraphs with pasted pictures and copy buttons for code blocks."""
    return pasted_image.render_words(text, lambda words: page_frame.render_code_blocks(words, paragraph_text_html))


def paragraph_text_html(text: str) -> str:
    """Keep paragraphs and list lines separate. Split sentences in text on one line."""
    paragraphs = BLANK_LINE.split(text.strip()) if "\n" in text else SENTENCE_END.split(text.strip())
    return "".join(change_page.review_prose_html(paragraph, inline=True) for paragraph in paragraphs if paragraph)


def unmarked_choices_html(text: str, link: Callable[[str], str]) -> str:
    """Show choice text without radio buttons when the choice boundaries are unknown."""
    lines = [part.strip() for part in re.split(r";\s+|\n+|(?<=[.!?])\s+", text) if part.strip()]
    return "<ul>" + "".join(f"<li>{link(change_page.inline_html(line))}</li>" for line in lines) + "</ul>"


def reviewed_choices(text: str) -> tuple[str, list[str]]:
    """Recognize a final group of labeled choice paragraphs after the context."""
    paragraphs = BLANK_LINE.split(text)
    start = len(paragraphs)
    while start and CHOICE_LABEL.match(paragraphs[start - 1]) is not None:
        start -= 1
    choices = paragraphs[start:]
    if len(choices) < 2 or any("\n" in choice for choice in choices):
        return text, []
    return "\n\n".join(paragraphs[:start]), choices


def text_sections(text: str, *, reviewed: bool = False, link: Callable[[str], str] = str) -> tuple[str, str]:
    """Show context, items, choices and the recommendation as separate sections."""
    rest, recommend = split_at(text, RECOMMEND_MARK)
    lead, choice_text = split_at(rest, CHOICES_MARK)
    paragraphs: list[str] = []
    if reviewed and not choice_text:
        lead, paragraphs = reviewed_choices(lead)
    lead, items, trailing = numbered_run(lead)
    if items and "\n" not in text:
        # In one paragraph, the text after the last item's first sentence is not part of that item.
        last = SENTENCE_END.split(items[-1], maxsplit=1)
        items[-1], trailing = last[0], last[1] if len(last) > 1 else ""
    choice_lead, choices, choice_trailing = numbered_run(choice_text)
    choices = paragraphs or choices
    if choice_text and not choices:
        marks = list(INLINE_CHOICE.finditer(choice_text))
        if len(marks) >= 2 and marks[0].start() == 0:
            choices = [choice_text[mark.start():end].strip().rstrip(";")
                       for mark, end in zip(marks, [mark.start() for mark in marks[1:]] + [len(choice_text)])]
            choice_lead = ""
    body = link(question_paragraphs(lead)) if lead else ""
    body += (item_list(items, link) if items else "") + (link(question_paragraphs(trailing)) if trailing else "")
    # Unmarked choices stay text because their boundaries do not identify safe answer values.
    if choice_text and not choices:
        body += '<h2>Choices</h2>' + page_frame.render_code_blocks(choice_text, lambda part: unmarked_choices_html(part, link))
    elif choice_lead:
        body += '<h2>Choices</h2>' + link(question_paragraphs(choice_lead))
    if choice_trailing:
        body += link(question_paragraphs(choice_trailing))
    if recommend:
        body += '<h2>Recommended</h2>' + link(question_paragraphs(recommend))
    return body, choice_list(choices, link)


def _refusal_command(context: str) -> tuple[str, str]:
    """Render the indented command before splitting the remaining text into sections."""
    context = context.replace("\r\n", "\n").replace("\r", "\n")
    command, _, rest = context.partition("\n\n")
    lines = command.splitlines()
    if lines and all(line.startswith("    ") for line in lines):
        return page_frame.copy_code_block("\n".join(line[4:] for line in lines)), rest
    return "", context


def question_parts(item: update_registration.OutstandingItem, *,
                   targets: item_links.LinkTargets = item_links.NO_ITEM_TARGETS,
                   location: item_links.ItemLinkLocation = item_links.ItemLinkLocation.STUDIO_PAGE) -> tuple[str, str]:
    """Return the question body and its choice buttons; a question stored as one text shows in sections."""
    return render_question_parts(item, lambda text: item_links.link_html(text, targets, location))


def render_question_parts(item: update_registration.OutstandingItem, link: Callable[[str], str]) -> tuple[str, str]:
    """Give each question text to the same reader for links and target selection."""
    if "parts" not in item:
        _, context = question_text(item)
        command, context = _refusal_command(context) if "permission_refusals" in item else ("", context)
        body, choices = text_sections(context, reviewed="reviewed" in item, link=link)
        body = command + body
    else:
        parts = item["parts"]
        same = parts["ask"].strip().rstrip("?.").casefold() == item["text"].strip().rstrip("?.").casefold()
        body = "" if same else link(page_frame.render_code_blocks(
            parts["ask"], lambda part: f'<p class="question-ask">{change_page.inline_html(part)}</p>'))
        if parts["context"].strip():
            body += '<h2>Context</h2>' + link(question_paragraphs(parts["context"]))
        if parts["items"]:
            body += item_list(parts["items"], link)
        if parts["recommend"].strip():
            body += '<h2>Recommended</h2>' + link(change_page.review_text_html(parts["recommend"], inline=True))
        choices = choice_list(parts["choices"], link)
    body += followup_sections(item, link)
    return body, choices


ANSWER_HELP = "A choice fills this. Edit it or write your own. Nothing sends until you press Answer."


def question_details(question: WaitingQuestion,
                     names: staff_names.StaffNames | staff_names.NameReading = staff_names.NameReading.CURRENT) -> str:
    """Show the source and the filed time under the question's buttons."""
    filed = datetime.fromisoformat(question.record.item["since"])
    names = names if isinstance(names, staff_names.StaffNames) else staff_names.read()
    source = names.source(question.record.asker) if question.record.asker in names.rows else html.escape(question.asker)
    lines = (("source", question.asker), ("date", filed.strftime("%Y-%m-%d")), ("time", filed.strftime("%H:%M")))
    return ('<dl class="change-details">'
            + ''.join(f'<dt>{label}:</dt><dd>{source if label == "source" else html.escape(value)}</dd>' for label, value in lines)
            + '</dl>')


def question_section(question: WaitingQuestion, browser: ReviewBrowser, feedback_rows: int,
                     names: staff_names.StaffNames | staff_names.NameReading = staff_names.NameReading.CURRENT) -> str:
    key = html.escape(question.key)
    body, choices = question_parts(question.record.item)
    title = question.record.item["text"] if "parts" in question.record.item else question_text(question.record.item)[0]
    owned = question.tab != "unrouted"
    # Without an owner there is no form, so the choices show as a list the user cannot pick.
    shown_choices = "" if owned else choices.replace('<input type="radio"', '<input type="radio" disabled')
    names = names if isinstance(names, staff_names.StaffNames) else staff_names.read()
    route = shown_question_route(question.record, names.members) if owned else QuestionRouteReading.UNAVAILABLE
    receivers = question_receivers(question.record, names.members, route) if owned else {}
    revision = route.signature if isinstance(route, QuestionRoute) else ""
    answer = page_frame.send_button("Answer", receivers.get("answer", page_frame.SendWithoutName.UNAVAILABLE),
                                    'name="outcome" value="answer" disabled data-needs-text')
    followup = page_frame.send_button("Followup", receivers.get("followup", page_frame.SendWithoutName.UNAVAILABLE),
                                      'name="outcome" value="followup" disabled data-needs-text')
    skip = page_frame.send_button("Skip", page_frame.SendWithoutName.SAVE_ONLY, 'name="outcome" value="skip"')
    form = '<p>No showrunner owns this question.</p>' if not owned else f'''<form method="post" action="{change_page.PAGE_NAME}">
<input type="hidden" name="row" value="{key}">
<input type="hidden" name="token" value="{row_token(browser, question.key)}">
<input type="hidden" name="question_revision" value="{revision}">{choices}
<label for="answer-{key}">Your answer</label>
<p class="answer-help" id="answer-help-{key}">{ANSWER_HELP}</p>
<textarea id="answer-{key}" name="feedback" rows="{feedback_rows}" aria-describedby="answer-help-{key}"></textarea>{page_frame.SAVE_WAIT}
<div class="question-actions">{answer}
{followup}
{skip}</div></form>'''
    return f'''<section hidden data-type="questions" data-key="{key}" data-tab="{html.escape(question.tab)}" data-pending="true">
<h1>{html.escape(title)}</h1>
{body}{shown_choices}
<p role="status" data-save-state hidden></p>{form}{question_details(question, names)}</section>'''


@dataclass(frozen=True)
class Rebuild:
    """One entry with its time, owner, and text."""

    at: str
    owner: str
    text: str


def rebuild_list(answer: rebuild_row.RebuildAnswer, changes: Mapping[str, rebuild_row.CachedChanges],
                 record: staff.StaffSnapshot, completed: tuple[need.CompletedNeedRecord, ...] = (),
                 damaged: Iterable[str] = ()) -> str:
    """Show waiting machines and completed requests."""
    def who(session: str) -> str:
        member = record.by_member_reference(session) if session else None
        return (f"{member.name} ({member.kind})" if member is not None
                else f"Unknown session: {session}" if session else "Unknown session")

    names = ["the Mac" if machine == "mac" else machine for machine in answer.machines]
    blocks: list[str] = []
    for machine_name, name in zip(answer.machines, names):
        records = next((machine.records for machine in answer.needs if machine.newest["machine"] == machine_name), ())
        items = [Rebuild(item["created_at"], who(item["requested_by"] or item["concerns"]),
                         item["reason"].strip() or need.NO_REASON)
                 for item in records]
        comparison = rebuild_row.matched_changes(answer, machine_name, changes.get(machine_name))
        display = rebuild_row.changes_for_display(answer, machine_name, comparison, records)
        staff_names_by_reference = staff_names.StaffNames(record)
        listed = owner_groups(items, staff_names_by_reference)
        if display.commits:
            more = f'<p>{display.more}</p>' if display.more else ''
            groups = [Rebuild(change.at, who(change.session), change.reason) for change in display.commits]
            listed += '<section class="rebuild-commits"><h3>Commits</h3>' + owner_groups(
                groups, staff_names_by_reference, heading="h4") + more + '</section>'
        elif display.fallback:
            listed += f'<p>{html.escape(display.fallback)}</p>'
        blocks.append(f'<article data-machine="{html.escape(machine_name)}"><h2>Rebuild {html.escape(name)}</h2>{listed}</article>')
    label = f"Rebuild {' and '.join(names)}" if names else ""
    if not blocks:
        blocks.append('<p>No rebuilds needed.</p>')
    if completed:
        names_by_reference = staff_names.StaffNames(record)
        history: list[str] = []
        for item in completed:
            at = need.completion_time(item)
            requester = who(item["requested_by"] or item["concerns"])
            metadata = names_by_reference.html(requester)
            words = html.escape(item["reason"].strip() or need.NO_REASON)
            history.append(f'<li>{words}<small>{html.escape(item["machine"])} · {metadata} · '
                           + f'<time datetime="{at.isoformat()}">{shown_time(at)}</time></small></li>')
        blocks.append('<section class="rebuild-history"><h2>Completed requests</h2><ul>'
                      + ''.join(history) + '</ul></section>')
    blocks.extend(f'<p class="rebuild-history" role="status">Cannot read completed request {html.escape(name)}.</p>'
                  for name in damaged)
    return (f'<div data-rebuilds data-count="{len(names)}" data-label="{html.escape(label, quote=True)}">'
            + ''.join(blocks) + '</div>')


def owner_groups(items: list[Rebuild],
                 names: staff_names.StaffNames | staff_names.NameReading = staff_names.NameReading.CURRENT,
                 *, heading: Literal["h3", "h4"] = "h3") -> str:
    """Group entries by owner and time, newest first."""
    owners: dict[str, dict[str, list[Rebuild]]] = {}
    names = names if isinstance(names, staff_names.StaffNames) else staff_names.read()
    for item in sorted(items, key=lambda item: need.request_time(item.at), reverse=True):
        owners.setdefault(item.owner, {}).setdefault(shown_time(need.request_time(item.at)), []).append(item)
    return ''.join(
        f'<div data-owner><{heading}>{names.html(owner)}</{heading}><dl>'
        + ''.join(f'<dt><time datetime="{html.escape(group[0].at, quote=True)}">{html.escape(shown)}</time></dt>'
                  + ''.join(f'<dd>{html.escape(item.text)}</dd>' for item in group)
                  for shown, group in times.items())
        + '</dl></div>' for owner, times in owners.items())


# Machines sit side by side when the frame is wide; under each owner, a time is a column beside its reasons.
REBUILD_STYLE = """<style>main{max-width:1124px}
[data-rebuilds]{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,420px),1fr));gap:32px 48px;align-items:start}
[data-rebuilds] article{overflow-wrap:anywhere}
[data-rebuilds] h2{margin:8px 0 0}[data-rebuilds] h3{font-size:17px;line-height:1.3;margin:24px 0 8px}
[data-rebuilds] h4{font-size:15px;line-height:1.3;margin:16px 0 8px}
[data-rebuilds] dl{display:grid;grid-template-columns:max-content minmax(0,1fr);column-gap:16px;row-gap:4px;margin:0;font-size:15px}
[data-rebuilds] dt{grid-column:1;color:light-dark(#5f5f5f,#b0b0b0)}[data-rebuilds] dd{grid-column:2;margin:0;min-width:0;overflow-wrap:anywhere}
[data-rebuilds] dd+dt,[data-rebuilds] dd+dt+dd{padding-top:8px}
.rebuild-history{grid-column:1/-1;overflow-wrap:anywhere}
.rebuild-history ul{list-style:none;margin:0;padding:0}
.rebuild-history li{margin-top:12px}
.rebuild-history small{display:block;color:var(--ink-3)}
@media (max-width:480px){[data-rebuilds] dl{display:block}[data-rebuilds] dd+dt{padding-top:12px}[data-rebuilds] dd+dt+dd{padding-top:0}}</style>"""


def render_rebuilds() -> bytes:
    """Render the status line's rebuild answer for the console's rebuild link and Rebuilds page."""
    config = conf.path("statusline")
    damaged: list[str] = []
    completed = need.read_completed_needs(damaged)
    rebuilds = rebuild_list(rebuild_row.read(config), rebuild_row.read_recorded_changes(config), staff.snapshot(),
                            completed, damaged)
    return page_frame.complete_detail(change_page.document(
        REBUILD_STYLE + '<h1 class="page-title">Rebuilds needed</h1>' + rebuilds, "Rebuilds needed"))


def showrunner_option(name: str, count: int, names: staff_names.StaffNames) -> str:
    """Render one option in the Showrunner menu."""
    label = "Owner unavailable" if name == "unrouted" else name
    value = html.escape(name)
    style = names.style(name, prop="--staff-color")
    return (f'<option data-showrunner="{value}" data-count="{count}"{style} value="{value}">'
            + f'{html.escape(label)} ({count})</option>')


def render(browser: ReviewBrowser, status: change_page.DeliveryStatus) -> bytes:
    started, read_at = time.perf_counter(), time.time()
    settings = conf.read("review_links")
    feedback_rows = settings.whole("feedback_rows")
    refresh_seconds = settings.number("page_refresh_seconds")
    request_timeout = settings.whole("page_request_timeout_seconds")
    card_motion = page_frame.CardMotion.read(settings)
    prepared = prepare(browser, status, settings=settings)
    names_read = staff_names.StaffNames(prepared.record)
    kind = browser.kind
    names = prepared.queues if kind == "changes" else prepared.question_tabs
    menus: list[str] = []
    for name in names:
        count = (sum(item.tab == name and item.waiting for item in prepared.changes) if kind == "changes"
                 else sum(item.tab == name for item in prepared.questions))
        menus.append(showrunner_option(name, count, names_read))
    cards = (''.join(section(item, feedback_rows, prepared.record, names=names_read) for item in prepared.changes)
             if kind == "changes"
             else ''.join(question_section(item, browser, feedback_rows, names_read) for item in prepared.questions))
    notice = ('<p role="status">' + html.escape(' '.join(prepared.notices))
              + ' <button type="button" data-retry-review-read>Retry</button></p>') if prepared.notices else ''
    content = (PAGE_STYLE + page_frame.title(change_page.TITLES[kind], "review", SCRIPT_VERSION)
               + f'<div data-review-content data-kind="{kind}" data-refresh-seconds="{refresh_seconds}"'
               + f' data-request-timeout-seconds="{request_timeout}" {card_motion.attributes()}>'
               + '<div data-showrunner-filter><label for="review-showrunner">'
               + names_read.role_label("showrunner", "Showrunner:") + '</label>'
               + '<select id="review-showrunner" aria-label="Showrunner"><option value="">All</option></select></div>'
               + '<template data-runner-options>' + ''.join(menus) + '</template>'
               + '<script type="application/json" data-change-orders>'
               + json.dumps(prepared.orders if kind == "changes" else {}).replace('<', '\\u003c') + '</script>'
               + '<p hidden role="status" data-save-notice></p>' + notice + cards
               + '<p hidden data-empty></p><div class="navigation"><button type="button" data-next hidden>Skip for now</button></div>'
               + '<noscript>Enable JavaScript to review items and use Skip for now.</noscript></div>'
               + '<script>const initial=' + json.dumps(browser.initial).replace('<', '\\u003c') + ';' + SCRIPT + '</script>')
    page = change_page.document(content, change_page.TITLES[kind])
    if kind == "changes":
        page = pasted_image.with_assets(page, settings)
    return page_frame.complete_detail(page_frame.rendered(page, started, read_at))


PAGE_STYLE = """<style>[hidden]{display:none!important}
[data-showrunner-filter]{display:flex;align-items:center;gap:8px;flex-wrap:nowrap;margin-bottom:16px}
[data-showrunner-filter] label{white-space:nowrap}
[data-showrunner-filter] select{font:inherit;min-width:0;max-width:100%;flex:1;min-height:44px;color:CanvasText;background:Canvas}
section+section{border:0;margin:0;padding:0}
.question-ask{font-weight:600}.question-items li{margin:8px 0}
[data-type="questions"] code{font:.9em ui-monospace,monospace;background:#8882;padding:1px 4px;border-radius:4px}
[data-type="questions"] pre{margin:8px 0}[data-type="questions"] pre code{font:inherit;background:none;padding:0}
.question-choices{display:grid;gap:8px;border:0;margin:16px 0;padding:0}
.question-choices legend{padding:0;margin-bottom:8px;font-weight:600}
.question-choices label{display:flex;gap:10px;align-items:flex-start;line-height:1.5;padding:10px 12px;border:1px solid #8886;border-radius:6px;cursor:pointer}
.question-choices label:has(:checked){border-color:Highlight;outline:1px solid Highlight}
.question-choices input{font:inherit;width:1em;height:1em;margin:.25em 0 0;flex:none}.question-choices label:has(:disabled){cursor:default}
""" + page_frame.ANSWER_HELP_STYLE + """
[data-type="questions"] textarea{width:100%;box-sizing:border-box;font:inherit}
.question-actions{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px}.question-actions button{margin:0}
:is(.question-actions,.answer-actions) button:disabled{opacity:.45;cursor:default}
.navigation{padding:12px 0;background:Canvas}.navigation:empty{display:none}button{min-height:44px}
</style>"""


def submit(browser: ReviewBrowser, body: str, status: change_page.DeliveryStatus, *,
           feedback_closes: bool = False, require_question_revision: bool = True, request: str = ""
           ) -> tuple[change_page.MessageDelivery | change_page.NoMessageDelivery, str]:
    fields = parse_qs(body, keep_blank_values=True, strict_parsing=True)
    required = {"row", "token", "outcome", "feedback"}
    if not required <= fields.keys() <= required | {"receiver", "question_revision"} or any(len(value) != 1 for value in fields.values()):
        raise question_record.AnswerRefused("use the answer form on this page")
    shown = fields.pop("receiver", None)
    revision = fields.pop("question_revision", [""])[0]
    key = fields["row"][0]
    outcome, words = fields["outcome"][0], fields["feedback"][0]

    def receiver_matches(receivers: Mapping[str, page_frame.SendReceiver]) -> bool:
        return shown is None or shown[0] == receiver_field(action_receiver(receivers, outcome, words))
    if not secrets.compare_digest(fields["token"][0].encode(), row_token(browser, key).encode()):
        raise question_record.AnswerRefused("row or page token does not match this page")
    prepared = prepare(browser, status)
    if key.startswith(("question/", new_item_dialog.KEY_PREFIX)):
        question = next((item for item in prepared.questions if item.key == key), None)
        if question is None:
            raise change_page.QuestionClosed()
        if outcome not in ("answer", "followup", "skip", "question", "feedback"):
            raise question_record.AnswerRefused("use the answer form on this page")
        if outcome != "skip" and not fields["feedback"][0].strip():
            raise question_record.AnswerRefused("enter an answer")
        if question.tab == "unrouted":
            raise change_page.QuestionAnswerRefused("No showrunner owns this question.")
        if require_question_revision and not revision:
            raise review_items.ReviewRecordChanged("This item changed. Check it again before saving.")
        with (status.locked(), update_registration.outstanding_lock(
                update_registration.outstanding_path_for_owner(question.owner))):
            try:
                record = update_registration.current_open_question(question.record, "questions")
            except update_registration.RegistrationFailure as error:
                raise change_page.QuestionClosed() from error
            route = question_route(record, staff.snapshot())
            if (revision and revision != route.signature) or not receiver_matches(route.receivers()):
                raise review_items.ReviewRecordChanged("This item changed. Check it again before saving.")
            return submit_question(replace(question, record=record), outcome, words, status, route=route,
                                   request=request)
    if revision:
        raise question_record.AnswerRefused("use the answer form on this page")
    found = next((item for item in prepared.changes if item.key == key), None)
    if found is None:
        # A repeated save uses its original signed token.
        source, separator, row_id = key.partition("/")
        paths = {path.stem.removeprefix(change_review.PREFIX): path
                 for path in change_review.lists_directory().glob(change_review.PREFIX + "*.md")}
        if moved_path := item_changes.path_for(change_review.lists_directory(), key):
            paths[source] = moved_path
            if item_changes.native(key):
                row_id = key
        elif not separator or source not in paths or re.fullmatch(r"C\d+", row_id) is None:
            raise question_record.AnswerRefused("this change is not on the page")
        empty: dict[str, str] = {}
        row = next((row for row in change_review.review_rows(paths[source]) if row["#"] == row_id), empty)
        verdict = change_review.current_verdict(row).words if moved_path else row.get("Verdict")
        if not verdict:
            raise question_record.AnswerRefused("this change is not on the page")
        routing = change_page.list_routing({paths[source]: change_review.review_snapshot(paths[source])})
        assignment = routing.owner_and_production(paths[source], row)
        owner = assignment.owner
        tab = owner.tab
        doc = assignment.production
        if isinstance(doc, UnavailableProduction):
            raise question_record.AnswerRefused("the production document is not available")
        page = change_page.AssignedReviewPage(paths[source], doc, (row_id,), row_token(browser, key), owner)
        found = WaitingChange(key, tab, page, row)
    if isinstance(found.page, UnavailableProduction):
        raise question_record.AnswerRefused("the production document is not available")
    if shown is not None and not receiver_matches(change_receivers(found.page.owner, prepared.record)):
        raise change_page.QuestionAnswerRefused("This item changed. Check it again before saving.")
    fields["row"] = [found.row["#"]]
    rewritten = urlencode({key: values[0] for key, values in fields.items()})
    delivery = change_page.submit(found.page, rewritten, status, prepared=prepared.queues[found.tab],
                                  feedback_closes=feedback_closes)
    answer = ""
    if fields["outcome"] not in (["validate"], ["question"]):
        saved = next(row for row in change_review.review_rows(found.page.review_list) if row["#"] == found.row["#"])
        answer = change_review.current_verdict(saved).words if item_changes.moved() else saved.get("Verdict", "")
    return delivery, answer


def question_message(outcome: change_page.QuestionOutcome, production: str, text: str, unit: str, words: str,
                     key: str = "") -> str:
    """The message the asker gets for an answer, a follow-up or a skip."""
    if outcome == "question":
        return change_page.review_ask_text(text, unit, words) + change_page.ASK_REPLY_HEADING + change_page.reply_command(key)
    lead = {"answer": "From the user (via the review page): ",
            "followup": "From the user (via the review page), a follow-up on your question: ",
            "feedback": "From the user (via Review), feedback sent: ",
            "skip": "From the user (via the review page), skipped for now; it stays open at the end of the list: "}[outcome]
    message = lead + text + (f"\nFor: {unit}" if unit else "")
    if outcome in ("answer", "feedback"):
        return message + "\n" + words
    if outcome == "followup":
        return (message + "\n" + words.strip() + "\nReply with this command; the question then returns to the user with your reply:\n"
                + f"~/.claude/scripts/lib/py ~/.claude/scripts/production/update_registration.py reply --production {shlex.quote(production)} "
                + f"--item {shlex.quote(text)} --text '<your reply>'")
    return message


def submit_review_change(item: review_items.ReviewItem, browser: ReviewBrowser, outcome: str, words: str,
                         status: change_page.DeliveryStatus) -> change_page.MessageDelivery | change_page.NoMessageDelivery:
    """Send the current row through the shared change action."""
    source = item.source
    assert isinstance(source, review_items.ChangeSource)
    assignment = source.assignment
    production = assignment.production
    if isinstance(production, UnavailableProduction):
        raise change_page.AnswerRefused('the production document is not available')
    row = source.row['#']
    token = row_token(browser, item.key)
    page = change_page.AssignedReviewPage(source.path, production, (row,), token, assignment.owner)
    prepared = change_review.ChangeQueue(item.queue, [urgency.Entry(item.queue_key, source.row)])
    superseded = ''
    if outcome == 'validate' and item.state == review_items.ReviewState.WAITING:
        # The exact row is already in the prepared queue after its wait ends.
        _ = change_page.row_production(page, source.row)
        superseded = status.supersede_wait(page, source.row, outcome)
    delivery = change_page.submit(page, urlencode({'row':row, 'token':token, 'outcome':outcome, 'feedback':words}),
                                  status, prepared=prepared, feedback_closes=True, defer_verdict_cleanup=True)
    if superseded and isinstance(delivery, change_page.MessageDelivery):
        return replace(delivery, message=delivery.message+'\n'+superseded)
    return delivery


def save_outcome(production: update_registration.QuestionScope, question: WaitingQuestion, outcome: change_page.QuestionOutcome, words: str,
                 identities: update_registration.QuestionStaff) -> update_registration.AnswerRelay:
    """Answer, send a follow-up or move the question to the end of its queue; return whom the message goes to."""
    text = question.record.item["text"]
    if outcome in ("answer", "feedback"):
        return update_registration.answer(production, text, identities=identities, only_open=True, from_review=True)
    if outcome == "question":
        return update_registration.followup(production, text, words, identities=identities, recipient=question.owner)
    if outcome == "followup":
        return update_registration.followup(production, text, words, identities=identities)
    skip_question(production, question)
    return update_registration.answer_relay(production, production.name, update_registration.question_asker(
        question.record.item, update_registration.OpenItemWithoutAsker(), identities), identities)



def skip_question(production: update_registration.QuestionScope, question: WaitingQuestion) -> None:
    urgency.move_to_end(update_registration.question_queue(production),
                        update_registration.item_key(question.owner, question.record.item["text"]),
                        datetime.now(production.zone).replace(tzinfo=None))


def save_checked_queue_outcome(route: QuestionRoute, question: WaitingQuestion, outcome: change_page.QuestionOutcome,
                               words: str, recipient: staff.StaffId) -> change_page.SavedNativeAsk | None:
    """Save the selected queue record with its checked route."""
    production = route.production
    if outcome == "skip":
        skip_question(production, question)
        return None
    if outcome in ("answer", "feedback"):
        asker = update_registration.question_member(production, question.record.item, route.identities)

        def record_result(path: Path, item: update_registration.OutstandingItem, now: datetime) -> None:
            owner = route.identities.record.by_id(question.owner)
            update_registration.record_answer(path, owner.name if owner is not None else question.owner, item, now)

        _ = update_registration.write_selected_item(
            question.record, production, "answer", lambda item, moment: item.update(asked_by=asker.id),
            close=True, history=record_result, closed_by="nate", answer_words=words)
        return None

    ask: change_page.SavedNativeAsk | None = None

    def record_followup(item: update_registration.OutstandingItem, now: datetime) -> None:
        nonlocal ask
        if "followup" in item:
            text = question.record.item["text"]
            raise update_registration.RegistrationFailure("followup", f"{text}: a follow-up already waits for the asker's reply")
        reason = review_events.require_waiting_why(words)
        item["followup"] = update_registration.PendingFollowup(
            text=words.strip(), sent=now.strftime("%Y-%m-%dT%H:%M"), recipient=recipient)
        item["waiting_why"] = reason
        if outcome == "question":
            events = review_events.decode(item.get("review_log", ""))
            event = update_registration.question_review_event(item, now, "nate", "question: " + words)
            item["review_log"] = review_events.encode((*events, event))
            ask = change_page.SavedNativeAsk(len(events), words.strip())

    _ = update_registration.write_selected_item(question.record, production, "followup", record_followup)
    return ask

def save_question_record(production: update_registration.QuestionScope, question: WaitingQuestion,
                         outcome: change_page.QuestionOutcome, words: str,
                         save: ExactQuestionSave | SelectedQuestionSave, *,
                         before_write: Callable[[], None],
                         recipient: staff.StaffId | change_page.NoDelivery = _NO_FOLLOWUP_DELIVERY) -> None:
    """Validate and write one canonical question under its owner's lock."""
    path = update_registration.outstanding_path(production)
    superseded = ''
    with update_registration.outstanding_lock(path):
        if isinstance(save, ExactQuestionSave):
            _ = save.verify_revision()
        records = update_registration.selected_question_records([question.record.path], (), None, owner=question.owner)
        if not records or records[0].owner != question.owner or records[0].status != 'open':
            raise review_items.ReviewRecordChanged('This question is no longer open.')
        current = replace(records[0], check_owner=question.record.check_owner)
        item = current.item
        pending = item.get('followup')
        if pending != question.record.item.get('followup'):
            raise review_items.ReviewRecordChanged('The follow-up on this question changed.')
        if current != question.record:
            raise review_items.ReviewRecordChanged('This question changed. Check it again before saving.')
        now = datetime.now(production.zone)
        events = review_events.decode(item.get('review_log', ''))
        if pending is not None:
            _ = item.pop('followup')
            superseded = f'User chose {outcome} before the answer; superseded the previous wait.'
            for event in ('Superseded followup: '+pending['text'], superseded):
                events = review_events.append(events, review_events.ReviewLog(now, 'nate', event))
        if outcome in ('answer', 'feedback'):
            current.item["closed_by"] = "nate"
            current = replace(current, status="closed", answer_words=words)
        elif outcome in ('followup', 'question'):
            assert isinstance(recipient, str)
            reason = review_events.require_waiting_why(words)
            item['followup'] = update_registration.PendingFollowup(
                text=words.strip(), sent=now.strftime('%Y-%m-%dT%H:%M'), recipient=recipient)
            item['waiting_why'] = reason
        else:
            raise change_page.AnswerRefused('choose an action on this card')
        label = 'feedback sent' if outcome == 'feedback' else outcome
        item['review_log'] = review_events.encode(review_events.append(
            events, update_registration.question_review_event(item, now, 'nate', label+': '+words)))
        # TEMPORARY: removed in List 2973 phase 2
        update_registration.write_question_record(current, assign_id=True, before_write=before_write)
        if current.status == 'closed':
            with review_items.after_store_write(question.key):
                update_registration.record_answer(path, production.name, item, now)
    if superseded and isinstance(production, Production):
        with review_items.after_store_write(question.key):
            update_registration.append_log(production, f"Review {production.name}/{item.get('review_id', current.path.stem)}: "+
                                           superseded, None, False)


@dataclass(frozen=True)
class ExactQuestionSave:
    """Save the selected question after its revision check."""

    verify_revision: Callable[[], object]


@dataclass(frozen=True)
class SelectedQuestionSave:
    """Save a Question selected without a page snapshot."""


@dataclass(frozen=True)
class QuestionQueueSave:
    """Save a question through its production queue."""


QUESTION_QUEUE_SAVE = QuestionQueueSave()


def question_receiver(owner: staff.StaffId, outcome: change_page.QuestionOutcome,
                      relay: update_registration.AnswerRelay) -> staff.StaffId:
    return owner if outcome in ("feedback", "question") else relay.recipient_or_owner(owner)


class QuestionRouteReading(Enum):
    RESOLVE = "resolve the Question route"
    UNAVAILABLE = "the Question route is unavailable"


@dataclass(frozen=True)
class QuestionRoute:
    production: update_registration.QuestionScope
    identities: update_registration.QuestionStaff
    relay: update_registration.AnswerRelay
    owner: staff.StaffId
    owner_receiver: page_frame.SendReceiver
    answer_receiver: page_frame.SendReceiver

    @property
    def revision(self) -> tuple[staff.StaffId, page_frame.SendReceiver, update_registration.AnswerRelay, page_frame.SendReceiver]:
        return self.owner, self.owner_receiver, self.relay, self.answer_receiver

    @property
    def signature(self) -> str:
        return hashlib.sha256(repr(self.revision).encode()).hexdigest()[:16]

    def receivers(self) -> dict[str, page_frame.SendReceiver]:
        return {"question": self.owner_receiver, "feedback": self.owner_receiver,
                "answer": self.answer_receiver, "followup": self.answer_receiver}


def question_route(record: update_registration.QuestionRecord, members: staff.StaffSnapshot) -> QuestionRoute:
    """Resolve the owner and answer relay from one staff snapshot."""
    identities = update_registration.QuestionStaff.for_record(members)
    sent = "review_submission" in record.item
    production = (review_submissions.sent_question_scope(record.owner, members) if sent else
                  update_registration.question_scope(record.owner, members))
    owner = receiver_names(members, (record.owner,))
    relay = (update_registration.AnswerRelay("", update_registration.NoAnswerRelay())
             if sent else question_relay(record, production, identities))
    answer = receiver_names(members, (question_receiver(record.owner, "answer", relay),))
    return QuestionRoute(production, identities, relay, record.owner, owner, answer)


def shown_question_route(record: update_registration.QuestionRecord, members: staff.StaffSnapshot
                         ) -> QuestionRoute | Literal[QuestionRouteReading.UNAVAILABLE]:
    try:
        return question_route(record, members)
    except (OSError, ValueError, ProductionRefusal, update_registration.RegistrationFailure):
        return QuestionRouteReading.UNAVAILABLE


def question_receivers(record: update_registration.QuestionRecord, members: staff.StaffSnapshot,
                       route: QuestionRoute | QuestionRouteReading = QuestionRouteReading.RESOLVE
                       ) -> dict[str, page_frame.SendReceiver]:
    """Use the same owner or relay that receives an answer or a follow-up."""
    if route is QuestionRouteReading.RESOLVE:
        route = shown_question_route(record, members)
    if isinstance(route, QuestionRoute):
        return route.receivers()
    owner = receiver_names(members, (record.owner,))
    return {"question": owner, "feedback": owner}


def submit_question(question: WaitingQuestion, outcome: change_page.QuestionOutcome, words: str,
                    status: change_page.DeliveryStatus, *,
                    save: ExactQuestionSave | SelectedQuestionSave | QuestionQueueSave = QUESTION_QUEUE_SAVE,
                    route: QuestionRoute | Literal[QuestionRouteReading.RESOLVE] = QuestionRouteReading.RESOLVE,
                    request: str = "") -> tuple[change_page.MessageDelivery, str]:
    """Save through the production API before the existing sender delivers the message to the asker."""
    if question.tab == "unrouted":
        raise change_page.QuestionAnswerRefused("No showrunner owns this question.")
    checked_route = isinstance(route, QuestionRoute)
    if route is QuestionRouteReading.RESOLVE:
        route = question_route(question.record, staff.snapshot())
    identities = route.identities
    production = route.production
    item = question.record.item
    if "review_submission" in item and outcome != "skip":
        current = replace(review_items.question_item(question.record, identities.record),
                          key=update_registration.open_item_key(question.record))
        send = cast(Callable[..., tuple[change_page.MessageDelivery, str]],
                    import_module("scripts.review_links.review_actions").sent_question_action)
        return send(
            current, question.record, production, "question" if outcome == "followup" else outcome, words, status,
            verify_revision=save.verify_revision if isinstance(save, ExactQuestionSave) else None, request=request)
    relay = route.relay
    recipient = question_receiver(question.owner, outcome, relay)
    message = question_message(outcome, production.name, item["text"], relay.unit, words, question.key)
    answer = words if outcome == "answer" else ""
    document = production.doc if isinstance(production, Production) else question.record.path.parent
    saved: change_page.StoredUserAnswer = {"saved": False, "saved_at": time.time(),
        "source": str(question.record.path), "production": str(document),
        "owner": question.owner, "question": item["text"], "answer": answer, "message": message, "kind": outcome}
    if request:
        saved["request"] = request
    page = change_page.UserQuestionPage(question.record.path, document, (question.record.path.stem,), "", saved)
    queue_save = isinstance(save, QuestionQueueSave)
    canonical_save = not queue_save or ("permission_refusals" in item and outcome in ("answer", "feedback"))
    # The delivery lock prevents startup recovery from reading an answer during its save.
    with status.locked():
        if queue_save and update_registration.read_question_record(question.record.path, question.owner).status != "open":
            raise change_page.QuestionClosed()
        previous_page = status.metadata_page(page)
        previous_slots = status.slots(page, page.rows[0])
        attempt = secrets.token_hex()
        intent = change_page.DeliveryIntent(attempt, "verdict", recipients=(recipient,))
        slots = change_page.DeliverySlots(change_page.NoDelivery(), intent)

        def claim_delivery() -> None:
            status.write_slots(page, page.rows[0], slots)
            status.request_attempts[attempt] = change_page.AttemptOwnership(status.path(page, page.rows[0]), "claimed")

        ask: change_page.SavedNativeAsk | None = None
        try:
            if canonical_save:
                selected = SelectedQuestionSave() if isinstance(save, QuestionQueueSave) else save
                save_question_record(production, question, outcome, words, selected,
                                     before_write=claim_delivery, recipient=recipient)
            else:
                claim_delivery()
                if checked_route or outcome == "question" or update_registration.list_question_path(question.record.path):
                    tracked = replace(question, record=replace(question.record, delivery_id=page.saved.get("question_id", "")))
                    ask = save_checked_queue_outcome(route, tracked, outcome, words, recipient)
                else:
                    saved_relay = save_outcome(production, question, outcome, words, identities)
                    recipient = question_receiver(question.owner, outcome, saved_relay)
        except BaseException as error:
            try:
                if attempt in status.request_attempts:
                    if canonical_save:
                        status.write_slots(previous_page, page.rows[0], previous_slots)
                    else:
                        status.clear_locked(page, page.rows[0], status.slots(page, page.rows[0]), "verdict")
            finally:
                _ = status.request_attempts.pop(attempt, None)
            if isinstance(error, update_registration.RegistrationFailure):
                raise change_page.QuestionClosed() from error
            raise
        intent = replace(intent, recipients=(recipient,))
        page = replace(page, saved={**saved, "saved": True})
        status.mark_review_saved(page, page.rows[0], replace(slots, verdict=intent), intent, saved_ask=ask)
        if not canonical_save and outcome not in ("skip", "question"):
            with review_items.after_store_write(question.key):
                label = "feedback sent" if outcome == "feedback" else outcome
                update_registration.record_review_log(question.record.path, label + ": " + words, owner=question.owner)
    return change_page.MessageDelivery(page, page.rows[0], (recipient,), message, attempt, (question.owner,)), answer


SCRIPT = (page_frame.DETAIL_END_SCRIPT + page_frame.REFRESH_SCRIPT + page_frame.MOTION_SCRIPT + page_frame.ACTION_STATUS_SCRIPT
          + page_frame.HELD_SEND_SCRIPT) + r'''
let content=document.querySelector('[data-review-content]');
const motion=createCardMotion(()=>content);
let rows,viewOrders,runnerOptions,showrunners,runnerMenu,next,empty,saveNotice;
let shownPage=content.outerHTML, heldPage=null, newestRequest=0, activeLoads=false, activeSaves=0;
const remembered=new Map(), kind=content.dataset.kind; let current=null, tab='', navigation=0, shownHash='';
function ordersFor(page,cards){
 const byKey=new Map(cards.map(row=>[row.dataset.key,row]));
 return new Map(Object.entries(JSON.parse(page.querySelector('[data-change-orders]').textContent))
  .map(([view,keys])=>[view,keys.map(key=>byKey.get(key)).filter(Boolean)]));
}
function bindReceivers(row,form){
 for(const route of row.querySelectorAll('[data-change-receiver]')){
  const action=route.dataset.changeReceiver,withWords=action==='works-with-words';
  const button=form?.querySelector('button[value="'+CSS.escape(withWords ? 'works' : action)+'"]');
  if(!button) continue;
  if(withWords){route.dataset.sendWithWords='';button.append(route);}
  else{
   const receiver=sendReceiver(route);
   if(receiver!==undefined) button.dataset.sendReceiver=receiver ?? '';
   route.remove();
  }
  updateSendLabel(button);
 }
}
async function refreshReceivers(row,form){
 const response=await fetch(location.href,{cache:'no-store'});
 if(!response.ok) return;
 const page=new DOMParser().parseFromString(await readCompleteDetail(response),'text/html');
 const fresh=page.querySelector('section[data-key="'+CSS.escape(row.dataset.key)+'"]');
 const freshForm=fresh?.querySelector('form');
 if(!freshForm || !form.isConnected) return;
 bindReceivers(fresh,freshForm);
 const revision=freshForm.elements.question_revision;
 if(revision){
  if(form.elements.question_revision) form.elements.question_revision.value=revision.value;
  else form.append(revision);
 }
 for(const button of form.querySelectorAll('button[name="outcome"]')){
  const replacement=freshForm.querySelector('button[value="'+CSS.escape(button.value)+'"]');
  if(!replacement) continue;
  const receiver=replacement.getAttribute('data-send-receiver');
  if(receiver===null) button.removeAttribute('data-send-receiver');
  else button.dataset.sendReceiver=receiver;
  button.querySelector('[data-send-with-words]')?.remove();
  const withWords=replacement.querySelector('[data-send-with-words]');
  if(withWords) button.append(withWords);
  updateSendLabel(button);
 }
}
function bindPage(){
 rows=[...content.querySelectorAll('section[data-key]')];
 viewOrders=ordersFor(content,rows);
 runnerOptions=[...content.querySelector('[data-runner-options]').content.children];
 showrunners=content.querySelector('[data-showrunner-filter]');runnerMenu=showrunners.querySelector('select');
 next=content.querySelector('[data-next]');empty=content.querySelector('[data-empty]');
 saveNotice=content.querySelector('[data-save-notice]');
 content.querySelector('[data-retry-review-read]')?.addEventListener('click',async event=>{
  const button=event.currentTarget,notice=button.parentElement;
  notice.hidden=true;
  button.disabled=true;
  button.setAttribute('aria-busy','true');
  try{await pageRefresh.refresh(true);}
  finally{notice.hidden=false;button.disabled=false;button.removeAttribute('aria-busy');}
 });
 runnerMenu.addEventListener('change',()=>{tab=runnerMenu.value;go(remembered.get(tab));});
 next.addEventListener('click',()=>advance(current));
 rows.forEach(row=>{
  const form=row.querySelector('form');
  bindReceivers(row,form);
  if(form) form.addEventListener('submit',event=>{event.preventDefault();save(row,form,event.submitter.value);});
  // A choice fills the answer box; the user can edit it, then presses Answer.
  const box=form?.querySelector('textarea');
  form?.querySelectorAll('input[name=choice]').forEach(choice=>choice.addEventListener('change',()=>{
   box.value=choice.value;box.dispatchEvent(new Event('input',{bubbles:true}));box.focus();
  }));
  for(const button of form?.querySelectorAll('button[value="question"],button[value="feedback"]') ?? [])
   button.dataset.needsText='';
  const needsText=()=>updateActions(form);
  if(box && form.querySelector('[data-needs-text]')){box.addEventListener('input',needsText);needsText();}
  const works=form?.querySelector('button:has([data-send-with-words])');
  if(box && works) box.addEventListener('input',()=>updateSendLabel(works));
 });
}
function viewRows(){return viewOrders.get(tab) || rows.filter(r=>tab==='' || r.dataset.tab===tab);}
function waiting(){return viewRows().filter(r=>r.dataset.pending==='true');}
function show(){
 const previous=current;
 const place=new URLSearchParams(location.hash.slice(1));
 const requested=place.has('row') ? place.get('row') : initial;
 tab=place.get('showrunner') || '';
 if(tab!=='' && !runnerOptions.some(option=>option.value===tab)) tab='';
 const pending=rows.filter(row=>row.dataset.pending==='true');
 runnerMenu.replaceChildren(new Option('All ('+pending.length+')',''),...runnerOptions.map(option=>{
  const item=option.cloneNode(true);
  item.textContent=(item.value==='unrouted' ? 'Owner unavailable' : item.value)+' ('+pending.filter(row=>row.dataset.tab===item.value).length+')';
  return item;
 }));runnerMenu.value=tab;
 current=rows.find(r=>r.dataset.key===requested && (tab==='' || r.dataset.tab===tab)) || waiting()[0] || null;
 empty.hidden=current!==null;
 empty.textContent=kind==='questions' ? (pending.length ? 'No questions for this showrunner.' : 'No questions to answer.') :
  (pending.length ? 'No changes for this showrunner.' : 'No changes to review.');
 const target=current, cards=rows;
 const navigationTarget=target?.querySelector('form:not([hidden]) .answer-actions') || content.querySelector('.navigation');
 const reveal=()=>{cards.forEach(row=>row.hidden=row!==target);navigationTarget.append(next);};
 if(previous && previous.dataset.key!==target?.dataset.key && previous.isConnected)
  void motion.switchCard(previous,target,reveal);
 else if(previous!==target){motion.finish();reveal();}
 else if(!previous) reveal();
 // A question has its own Skip, which the server keeps.
 next.hidden=kind==='questions' || !waiting().some(r=>r!==current);
 if(current) remembered.set(tab,current.dataset.key);
 // The default place, All with no card, keeps a plain URL.
 history.replaceState(null,'',tab || current ? '#'+new URLSearchParams({showrunner:tab,row:current?.dataset.key || ''}) : location.pathname+location.search);
 shownHash=location.hash;
 // The console records this place in its own URL, so a reload or a shared link opens it again.
 if(parent!==window) parent.postMessage('console-place',location.origin); }
function clearNotice(){delete saveNotice.dataset.key;showActionFailure(saveNotice);}
function go(key){navigation++;clearNotice();location.hash=new URLSearchParams({showrunner:tab,row:key || ''});show();}
function advance(row){
 const ordered=viewRows(), at=ordered.indexOf(row), candidates=waiting();
 const following=candidates.find(r=>ordered.indexOf(r)>at) || candidates[0];
 go(following?.dataset.key || ''); }
// While an answer waits for its reply, its words cannot change and no second press is possible.
function updateActions(form){
 const waiting=form.dataset.saving==='true';
 form.elements.feedback.readOnly=waiting;
 for(const choice of form.querySelectorAll('input[name=choice]')) choice.disabled=waiting;
 for(const button of form.querySelectorAll('button[name=outcome]'))
  button.disabled=waiting || (button.hasAttribute('data-needs-text') && !form.elements.feedback.value.trim());
}
async function save(row,form,outcome){
 if(form.dataset.saving==='true') return;
 const button=form.querySelector('button[name="outcome"][value="'+CSS.escape(outcome)+'"]');
 const receiver=sendReceiver(button);
 activeSaves++;let saved=false,changedReceiver=false;
 clearNotice();form.dataset.saving='true'; const state=row.querySelector('[data-save-state]'), position=navigation;
 const data=new URLSearchParams(new FormData(form));
 data.set('row',row.dataset.key);data.set('outcome',outcome);data.delete('choice');
 data.set('receiver',receiver ?? '');
 updateActions(form);
 const skip=kind==='questions' && outcome==='skip';
 if(skip) data.set('feedback','');
 form.querySelectorAll('button[name=outcome]').forEach(b=>b.setAttribute('aria-pressed',String(b.value===outcome)));
 showActionFailure(state);
 let left=false;
 function leave(){
  left=true;
  row.dataset.pending='false';
  if(current===row && (tab==='' || tab===row.dataset.tab) && navigation===position) advance(row);
  else show();
  motion.settled().then(()=>{if(row.dataset.pending==='false') form.hidden=true;});
 }
 function restore(undone,reason){
  showActionFailure(state,reason);
  row.dataset.pending='true';form.hidden=false;
  if(skip && undone){
   form.querySelectorAll('button[name=outcome]').forEach(button=>button.removeAttribute('aria-pressed'));
   if(navigation===position+1){
    go(row.dataset.key);
    showActionFailure(saveNotice,'Undone.');
    return;
   }
  }
  show();
  if(current!==row && reason){
   const open=document.createElement('button');open.type='button';open.textContent='Open it';
   open.addEventListener('click',()=>go(row.dataset.key));
   const label=row.dataset.shown || row.querySelector('h1')?.textContent || row.dataset.key;
   const message=undone ? 'Undone: '+label+'. It is back in the list.' : label+'. '+reason;
   showActionFailure(saveNotice,message);
   saveNotice.dataset.key=row.dataset.key;
   saveNotice.append(' ',open);
  }
 }
 let restored=false,skipPosition=position+1;
 function onUndo(){
  restored=true;
  showActionFailure(form.querySelector('[data-save-wait]'));
  restore(true,new SendUndone().message);
  return message=>{
   restored=false;
   showActionFailure(state);
   const lateSkip=skip && current===row;
   row.dataset.pending='false';
   form.hidden=true;
   if(current===row) advance(row);
   else show();
   if(lateSkip) skipPosition=navigation;
   showActionFailure(saveNotice,message);
  };
 }
 try{
  // Without a browser copy, the words stay in view until the server has them.
  const options={onUndo,onStored:stored=>{if(stored) leave();},closedStatus:form.querySelector('[data-save-wait]'),itemName:row.dataset.shown || row.dataset.key,buttonName:button?.textContent.trim() || outcome,
   method:'POST',body:data,headers:{Accept:'application/json'},requestTimeoutSeconds:pageRequestSeconds()};
  const response=await heldFetch(form.action,options,receiver);
  const reply=await response.json();
  if(!response.ok){
   changedReceiver=reply.reason==='This item changed. Check it again before saving.';
   throw new Error(reply.reason || 'The answer could not be saved.');
  }
  if(reply.applied===false){restore(false,'');return;}
  saved=true;
  if(!left) leave();
  showMovedItem(reply);
  if(skip){
   const stillNext=navigation===skipPosition;
   rows=rows.filter(card=>card!==row);rows.push(row);
   row.dataset.pending='true';form.hidden=false;
   if(!current && stillNext) go(row.dataset.key);
   else show();
   if(stillNext) showActionFailure(saveNotice,'Skipped.');
  }
 }catch(error){
  const undone=error instanceof SendUndone;
  const reason=error instanceof SyntaxError ? 'The answer could not be saved.' : error.message;
  if(!undone || !restored) restore(undone,reason);
 }finally{
  if(changedReceiver) await refreshReceivers(row,form).catch(()=>{});
  form.dataset.saving='false';updateActions(form);activeSaves--;pageRefresh.changed();
  // Read after the save, so an older response cannot restore the saved item.
  if(saved){await motion.settled();heldPage=null;newestRequest++;pageRefresh.refresh(true);}
  else applyHeldPage();
 }
}
function detailKey(detail){
 const owner=detail.closest('[data-key]');
 return owner?.dataset.key+'/'+[...owner.querySelectorAll('details')].indexOf(detail);
}
// A draft can wait on a card that is not shown, so this counts every form that is not done.
function holdsText(){
 return [...content.querySelectorAll('textarea,input[type=text]')].some(field=>field.value!=='' && !field.closest('form')?.hidden);
}
// The end of a save can apply a waiting page without the pause of the refresh.
function applyHeldPage(){
 if(!heldPage || activeSaves || document.feedbackPane || holdsText()) return;
 const fresh=heldPage;heldPage=null;
 if(fresh.outerHTML===shownPage) return;
 const opened=new Set([...content.querySelectorAll('details[open]')].map(detailKey));
 const left=scrollX,top=scrollY,focused=document.activeElement;
 const controlId=focused===runnerMenu ? focused.id : '';
 const fieldRow=focused?.closest('[data-key]')?.dataset.key;
 const fieldName=focused?.matches('textarea,input[type=text]') ? focused.name : '';
 const selection=[focused?.selectionStart,focused?.selectionEnd,focused?.selectionDirection];
 const ordered=viewRows(), previous=ordered.indexOf(current),following=ordered.slice(previous+1).map(row=>row.dataset.key);
 const freshRows=[...fresh.querySelectorAll('section[data-key]')];
 const candidates=(ordersFor(fresh,freshRows).get(tab) || freshRows.filter(row=>tab==='' || row.dataset.tab===tab))
  .filter(row=>row.dataset.pending==='true');
 const keep=candidates.find(row=>row.dataset.key===current?.dataset.key);
 const chosen=keep || following.map(key=>candidates.find(row=>row.dataset.key===key)).find(Boolean) || candidates[0];
 const notice=!saveNotice.hidden && (!saveNotice.dataset.key ||
  freshRows.some(row=>row.dataset.key===saveNotice.dataset.key && row.dataset.pending==='true')) ? saveNotice : null;
 const failures=new Map(rows.flatMap(row=>{
  const status=row.querySelector('[data-save-state]');
  return status?.textContent ? [[row.dataset.key,status.textContent]] : [];
 }));
 motion.finish();
 shownPage=fresh.outerHTML;content.replaceWith(fresh);content=fresh;bindPage();
 for(const row of rows){
  const status=row.querySelector('[data-save-state]');
  if(status && row.dataset.pending==='true' && failures.has(row.dataset.key))
   showActionFailure(status,failures.get(row.dataset.key));
 }
 content.querySelectorAll('details').forEach(detail=>detail.open=opened.has(detailKey(detail)));
 history.replaceState(null,'','#'+new URLSearchParams({showrunner:tab,row:chosen?.dataset.key || ''}));
 show();
 if(notice){saveNotice.replaceWith(notice);saveNotice=notice;}
 if(controlId) content.querySelector('#'+controlId)?.focus({preventScroll:true});
 const field=rows.find(row=>row.dataset.key===fieldRow)?.querySelector('[name="'+fieldName+'"]');
 if(field && !field.closest('section').hidden){field.focus({preventScroll:true});field.setSelectionRange(...selection);}
 window.scrollTo({left,top,behavior:'instant'});pageRefresh.restart();
}
async function refreshPage(supersede=false,current=()=>true,pauseForTyping=()=>{}){
 if(activeLoads && !supersede) return;
 const request=++newestRequest;
 activeLoads=true;
 try{
  const response=await fetch(location.href,{cache:'no-store'});
  if(!response.ok) throw new Error('HTTP '+response.status);
  const markup=await readCompleteDetail(response,'The page has no review list.');
  const pause=pauseForTyping();
  if(pause) await pause;
  if(!current()) return;
  const page=new DOMParser().parseFromString(markup,'text/html');
  const fresh=page.querySelector('[data-review-content]');
  if(request!==newestRequest || !current()) return;
  const newer=reloadForNewScript(page,()=>activeSaves>0);if(newer) return newer;
  if(!fresh) throw new Error('The page has no review list.');
  heldPage=fresh;applyHeldPage();return pageRefreshFacts(page);
 }finally{if(request===newestRequest) activeLoads=false;}
}
const pageRefresh=createPageRefresh(refreshPage,()=>content.dataset.refreshSeconds,()=>
 activeSaves ? 'An answer is saving.' : holdsText() ? 'You have text in a field.' : '');
document.addEventListener('input',()=>{applyHeldPage();pageRefresh.changed();});
window.addEventListener('hashchange',()=>{if(location.hash!==shownHash){navigation++;clearNotice();}show();});
bindPage();show();
'''
VERSION_PARTS = (change_page.DOCUMENT_ASSETS, PAGE_STYLE, SCRIPT, page_frame.COPY_BUTTON)
SCRIPT_VERSION = page_version.script_version(*VERSION_PARTS)
