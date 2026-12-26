"""Read the records of a stored Studio request without a claim, a repair or a send."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from urllib.parse import parse_qsl, urlsplit

from scripts.alerts import registry, switch
from scripts.build_queue import admission_state, admission_wire, kill_action, limits_view
from scripts.buildlog import store
from scripts.for_you.action import ActionNotFound, ActionStore
from scripts.lib import autocompact, conf, live_settings, models_registry, user_zone
from scripts.production import (
    change_review, item_changes, list_exchange, list_records, pause_tree, producer_map, queue_order, staff, the_list, update_registration,
)
from scripts.review_links import (
    accounts_page, alerts_page, answer_sources, change_browser, change_page, console, console_tune, for_you, for_you_page, go_ledger,
    image_store, images, list_page, list_question_delivery, machines_page, moved_saves, new_item, new_item_dialog, org_chart, pause_actions, question_record,
    review_actions, review_events, review_items, review_link, review_page, review_save_bug, review_submissions, send_hold, serve,
    settings_page, settings_zone, studio_page, unapplied_saves,
)
from scripts.whoami import agent_accounts
from scripts.whoami.note_file import InvalidAccountLabel
from scripts.review_links.send_hold import Done as Done, NotDone as NotDone, Partly as Partly, Receipt as Receipt


def check(path: str, headers: Mapping[str, str], body: bytes, request_id: str) -> Receipt:
    """Use the action ID in the body when it differs from the Undo ID."""
    route = urlsplit(path)
    root = review_link.review_root().resolve()
    note = unapplied_saves.find(root, request_id)
    if isinstance(note, unapplied_saves.Note):
        expected = note.feedback()
        if not note.keeper:
            status = change_page.DeliveryStatus(root)
            page = review_actions.action_feedback_page(status, note.row, "feedback", expected.words.strip(), note.hold, "")
            stored = status.metadata_page(page)
            if (isinstance(stored, change_page.ReviewMessagePage) and "action_feedback" in stored.saved
                    and stored.saved["owner"] == note.producer and stored.delivery_confirmed()):
                return Done(note.reply(), kept=True)
            return Partly("not-applied")
        feedback = the_list.feedback_requests(list_records.load(note.keeper, note.identity)).get(note.request)
        if (feedback is not None and feedback.state == "sent" and feedback.action == "not-applied"
                and feedback.words == expected.words and feedback.form_words == expected.form_words
                and feedback.recipient_id(note.keeper) == note.producer):
            return Done(note.reply(), kept=True)
        return Partly("not-applied")
    pictures = any(key.lower() == send_hold.PICTURES_HEADER.lower() for key in headers)
    if route.path in serve.NEW_ITEM_PATHS or route.path == serve.QUEUE_MOVE_PATH:
        payload = cast(dict[str, object], json.loads(body))
        request = str(payload.get("request_id", send_hold.action_id(request_id)))
        return _build_move(request) if route.path == serve.QUEUE_MOVE_PATH else _filing(root, request, pictures=pictures)
    if route.path == studio_page.PAGE_PATH and route.query == list_page.DELIVERED_SEEN_QUERY:
        keys = cast(dict[str, list[str]], json.loads(body))["keys"]
        missing = console.item_news(root, list_page.DELIVERED_NEWS_SCOPE, frozenset(keys))
        return NotDone() if missing else Done({})
    if route.path == pause_actions.PATH:
        return _pause(pause_actions.Request.read(cast(object, json.loads(body))))
    fields = dict(parse_qsl(body.decode(), keep_blank_values=True))
    if route.path == review_page.SAVE_FAILURE_PATH:
        return _review(root, fields.get("failure_attempt", ""), card=fields.get("row", ""))
    if route.path == settings_page.PAGE_PATH:
        preference = _preference(root, fields)
        if isinstance(preference, Done):
            settings_page.sync_folder(root)
        return preference
    if route.path == alerts_page.PAGE_PATH:
        return _alert(fields)
    if route.path == accounts_page.PAGE_PATH:
        return _account(root, fields)
    if route.path == kill_action.PATH:
        result = kill_action.KillActions(root).receipt(fields["reference"], int(fields["kill_number"]))
        return NotDone() if isinstance(result, kill_action.NoStopRoute) else Done({"result": result})
    key = fields.get("row", "")
    if route.path == for_you_page.CLEAR_PATH and fields.get("card", "").startswith("close-refusal/"):
        owner, filename, _ = for_you.refusal_close_parts(fields["card"])
        key = f"question/{owner}/{filename}"
    if (route.path in (*serve.CARD_SAVE_PATHS, for_you_page.CLEAR_PATH)
            or re.fullmatch(change_browser.FOLDER + r"/changes\.html", route.path)) and serve.moved_card(key):
        header = review_page.SAVE_ATTEMPT_HEADER.lower()
        attempt = next((value for name, value in headers.items() if name.lower() == header), send_hold.action_id(request_id))
        since = 0.0
        if route.path not in serve.CARD_SAVE_PATHS and send_hold.valid_hold_id(request_id):
            try:
                stored = cast(send_hold.PendingFile, json.loads((root / send_hold.HOLD_FOLDER / f"{request_id}.json").read_text()))
                if "due" in stored:
                    since = stored.get("first_stored", stored.get("received", stored["due"]))
            except FileNotFoundError:
                pass
        return decide(root, route.path, fields, key, request_id, fields.get("failure_attempt", attempt), since).receipt
    if re.fullmatch(change_browser.FOLDER + r"/changes\.html", route.path):
        due = 0.0
        if send_hold.valid_hold_id(request_id):
            hold_path = root / send_hold.HOLD_FOLDER / f"{request_id}.json"
            try:
                pending = cast(send_hold.PendingFile, json.loads(hold_path.read_text()))
            except FileNotFoundError:
                return NotDone()
            due = pending.get("first_stored", pending["due"])
        header = review_page.SAVE_ATTEMPT_HEADER.lower()
        attempt = next((value for name, value in headers.items() if name.lower() == header), send_hold.action_id(request_id))
        return browser_receipt(root, fields, due, attempt)
    if route.path in serve.LIST_ACTION_PATHS:
        return _list_action(root, fields, send_hold.action_id(request_id))
    if route.path == go_ledger.GO_PATH and fields.get("delivery-mode") in ("lost", "unsent"):
        find_note = list_page.lost_go_note if fields["delivery-mode"] == "lost" else list_page.unsent_go_note
        kept = find_note(root, root, body.decode())
        # The List timer repeats the message after the item has it.
        saved = isinstance(kept, unapplied_saves.Note) and kept.request in the_list.feedback_requests(
            list_records.load(kept.keeper, kept.identity))
        return Done(kept.reply(), kept=True) if isinstance(kept, unapplied_saves.Note) and saved else NotDone()
    if route.path in (go_ledger.GO_PATH, go_ledger.GO_NO_PATH):
        return _go(root, fields, route.path == go_ledger.GO_NO_PATH, request_id)
    if route.path == for_you_page.CLEAR_PATH:
        return _clear(fields["card"])
    if route.path == console_tune.PAGE_PATH:
        return _setting(fields)
    if route.path == images.PAGE_PATH:
        return _picture(root, fields, pictures=pictures)
    if route.path in serve.CARD_SAVE_PATHS:
        header = review_page.SAVE_ATTEMPT_HEADER.lower()
        attempt = next((value for key, value in headers.items() if key.lower() == header), send_hold.action_id(request_id))
        attempt = fields.get("failure_attempt", attempt)

        def page_reply(receipt: Receipt) -> Receipt:
            # An attempt query needs only the status. A held POST replaces the page reply.
            if isinstance(receipt, Done) and send_hold.valid_hold_id(request_id):
                return Done({"answer": "", "delivery_pending": False, "detail_unavailable": True, **receipt.response})
            return receipt

        if fields.get("outcome") == "done":
            try:
                action = ActionStore().get(fields["row"])
            except ActionNotFound:
                return NotDone()
            return page_reply(Done({"outcome": "saved", "words_saved": False})) if action.status == "done" else NotDone()
        if fields.get("outcome") == "later" and fields.get("studio_item") and fields.get("request"):
            keeper, identity = fields["studio_item"].split("/")
            item = list_records.load(staff.StaffId(keeper), identity)
            notice = the_list.feedback_requests(item).get(fields["request"])
            if notice is not None and notice.action == "park" and notice.state != "sent":
                return Partly("owner-message")
        outcome = _review(root, attempt, path=route.path)
        if fields.get("row", "").startswith(("question/", "submission/question/")) and fields.get("outcome") in ("question", "answer"):
            notice = _conversation(root, fields["row"], attempt)
            if isinstance(notice, Partly) or isinstance(outcome, NotDone):
                return page_reply(notice)
        return page_reply(outcome)
    return NotDone()


@item_changes.session
def decide(root: Path, path: str, fields: dict[str, str], key: str, request: str,
           attempt: str, since: float) -> moved_saves.Decision:
    """Finish an earlier write before selecting the ordinary action or a message."""
    action = moved_saves.Action
    change = review_items.change_key(key)
    change_path = item_changes.path_for(change_review.lists_directory(), key) if change else None
    if change_path:
        index = item_changes.index()
        row = index.items[index.holders[key]]
    else:
        row = moved_saves.destination(key)
    ordinary = change_path is not None
    prior: Receipt = NotDone()
    if path == for_you_page.CLEAR_PATH:
        owner, filename, episode = for_you.refusal_close_parts(fields["card"])
        record = update_registration.read_filed_staff_question(owner, filename, staff.snapshot())
        if (isinstance(record, update_registration.QuestionRecord)
                and update_registration.staff_question_exchange_id(record.item) == episode):
            ordinary = update_registration.list_question_path(record.path) and record.status == "open"
            if since and record.status == "closed" and any(
                    event.who == "nate" and event.words == "Closed in Studio." and event.time.timestamp() >= since
                    for event in review_events.decode(record.item.get("review_log", ""))):
                prior = Done({})
    else:
        if path in serve.CARD_SAVE_PATHS and not change_path:
            prior = _review(root, attempt)
            if fields.get("outcome") == "later" and fields.get("studio_item") and fields.get("request"):
                keeper, identity = fields["studio_item"].split("/")
                item = list_records.load(staff.StaffId(keeper), identity)
                notice = the_list.feedback_requests(item).get(fields["request"])
                if notice is not None and notice.action == "park":
                    prior = Done({"outcome": "saved"}) if notice.state == "sent" else Partly("owner-message")
            if isinstance(row, list_records.ScannedListRow) and fields.get("outcome") in ("answer", "question"):
                conversation = _conversation_item(root, row, attempt)
                if isinstance(conversation, Partly) or isinstance(prior, NotDone):
                    prior = conversation
        if change_path and isinstance(row, list_records.ScannedListRow) and isinstance(prior, NotDone):
            prior = change_receipt(root, row, change_path, key, request, fields)
            if path in serve.CARD_SAVE_PATHS and isinstance(prior, Done):
                prior = Done({"outcome": "saved", "words_saved": bool(fields.get("feedback", "").strip())})
        elif (since or key.startswith(("question/", "submission/question/"))) and not change and path not in serve.CARD_SAVE_PATHS:
            prior = browser_receipt(root, fields, since, attempt)
        if (key.startswith(("question/", "submission/question/"))
                and isinstance(row, list_records.ScannedListRow) and row.item.question_registration):
            registration = update_registration.read_question_metadata(row.item.id, row.item.question_registration)
            ordinary = (registration.status == "open" and row.item.state is not list_records.ItemState.CLOSED
                        and row.item.conversation is not None
                        and row.item.conversation.turn is not list_exchange.ConversationTurn.CLOSED)
    if isinstance(prior, Partly) or isinstance(prior, Done) and "studio_url" not in prior.response:
        return moved_saves.Decision(action.ORIGINAL, prior)
    moved = _message_receipt(root, row, request, fields.get("feedback", ""))
    if isinstance(moved, NotDone) and isinstance(prior, Done):
        moved = prior
    if isinstance(moved, NotDone) and ordinary:
        return moved_saves.Decision(action.ORDINARY, moved)
    return moved_saves.Decision(action.MESSAGE, moved)


def moved_message_sent(root: Path, key: str, request: str) -> bool:
    return isinstance(moved_receipt(root, key, request, ""), Done)


def moved_receipt(root: Path, key: str, request: str, words: str) -> Receipt:
    """Only the request proves a save. The old record always reads as closed."""
    return _message_receipt(root, moved_saves.destination(key), request, words)


def _message_receipt(root: Path, row: list_records.ScannedListRow | moved_saves.StoredRecord,
                     request: str, words: str) -> Receipt:
    if isinstance(row, moved_saves.StoredRecord):
        draft = moved_saves.question_draft(request)
        filing = _filing(root, draft)
        if not isinstance(filing, Done):
            return filing
        folder = review_submissions._request_folder(draft)  # pyright: ignore[reportPrivateUsage]
        target = the_list.review_reservation(folder / "list-number")
        if isinstance(target, the_list.NextNumber):
            return Partly("filing-receipt")
        url = review_page.report_url(target)
    else:
        notice = the_list.feedback_requests(row.item).get(request)
        if notice is None or notice.action != "moved-form":
            return NotDone()
        if notice.state != "sent":
            return Partly("owner-message")
        url = moved_saves.studio_url(row)
    return Done({"outcome": "saved", "answer": "Saved", "words_saved": bool(words.strip()),
                 "studio_url": url, "detail_closed": True})


def change_receipt(root: Path, holder: list_records.ScannedListRow, path: Path, key: str, request: str,
                   fields: Mapping[str, str]) -> Receipt:
    """Identify a browser save by the original request on this change."""
    cells = item_changes.cells(holder.item, key)
    event = next((entry for entry in review_events.decode(cells.get("Review log", ""))
                  if request and entry.feedback_request_id in (
                      request, change_review.LIST_VERDICT_MARK + request,
                      change_review.LIST_VERDICT_MARK + "list-" + request)), None)
    if event is None:
        asked = (_question(root, holder.keeper, holder.item, list_question_delivery.work_request(key, request))
                 if request else NotDone())
        return Done({"answer": ""}) if isinstance(asked, Done) else asked
    row = cells["#"]
    page = change_page.ReviewPage(path, path.parent, (row,), "")
    status = change_page.DeliveryStatus(root)
    if event.words.startswith("feedback: "):
        feedback = change_page.feedback_row(key, request)
        saved = status.metadata_page(change_page.ReviewPage(root / ".review-action-feedback", root, (feedback,), ""))
        if isinstance(saved, change_page.ReviewMessagePage) and not saved.delivery_confirmed():
            return Partly("owner-message")
    slots = status.slots(page, row)
    if any(intent.attempt in (request, "list-" + request) for intent in slots.intents()) or (
            isinstance(slots.question, change_page.OpenQuestion) and slots.question.question_id == request
            and isinstance(slots.question.delivery, change_page.DeliveryIntent)):
        return Partly("owner-message")
    answer = event.words if fields.get("outcome") in ("works", "not works") else ""
    return Done({"answer": answer})


def browser_receipt(root: Path, fields: dict[str, str], due: float, request: str) -> Receipt:
    """Delivery recovery owns a pending message after the browser saves the action.

    Only the same request proves the save of a question. Equal words can be a new decision.
    """
    key, outcome, words = fields["row"], fields["outcome"], fields["feedback"]
    status = change_page.DeliveryStatus(root)
    if key.startswith(("question/", "submission/")):
        try:
            card = review_items.read_reply_target(root, key, staff.snapshot())
        except review_items.ReviewRecordMissing:
            if not key.startswith("submission/question/") or not moved_saves.is_moved(key):
                return NotDone()
            from scripts.production import obsolete_records

            source_record = obsolete_records.old_records().sources.get(key)
            if source_record is None:
                return NotDone()
            path = source_record.path
        else:
            if not isinstance(card.source, review_items.QuestionSource):
                return NotDone()
            path = card.source.record.path
        page = status.metadata_page(change_page.ReviewPage(path, path.parent, (path.stem,), ""))
        if not isinstance(page, change_page.UserQuestionPage):
            return NotDone()
        saved = page.saved
        if not request or saved.get("request") != request:
            return NotDone()
        slots = status.slots(page, path.stem)
        if not (saved["saved"] or status.has_review_save_receipt(page, path.stem, slots.verdict)):
            return NotDone()
        return Done({"answer": saved["answer"]})
    source, _, row = key.partition("/")
    if Path(source).name != source or not re.fullmatch(r"C[0-9]+", row):
        return NotDone()
    path = change_review.lists_directory() / f"{change_review.PREFIX}{source}.md"
    page = change_page.ReviewPage(path, path.parent, (row,), "")
    slots = status.slots(page, row)
    text = "\n".join(words.splitlines())
    if due and outcome in ("validate", "question", "feedback"):
        # Answers and delivery updates preserve the original handoff time.
        handed = change_page.read_handed_at(status.path(page, row))
        if not handed or datetime.fromisoformat(handed).timestamp() < due:
            return NotDone()
    if outcome == "validate":
        validation = slots.validation
        if isinstance(validation, (change_page.DeliveryIntent, change_page.ValidationRequested)) and validation.feedback == text:
            return Done({"answer": ""})
    elif outcome in ("question", "feedback"):
        question = slots.question
        if (isinstance(question, (change_page.OpenQuestion, change_page.AnsweredQuestion))
                and question.text == text and isinstance(question, (change_page.OpenFeedback, change_page.CompletedFeedback)) == (outcome == "feedback")):
            return Done({"answer": ""})
    elif outcome in ("works", "not works"):
        if path.stat().st_mtime < due:
            return NotDone()
        verdict = next((entry.get("Verdict", "") for entry in change_review.review_rows(path) if entry["#"] == row), "")
        summary = " ".join(line.strip() for line in text.splitlines() if line.strip())
        if verdict == (f"{outcome}: {summary}" if summary else outcome):
            return Done({"answer": verdict})
    return NotDone()


def _conversation(root: Path, key: str, attempt: str) -> Receipt:
    try:
        card = review_items.read_reply_target(root, key, staff.snapshot())
    except review_items.ReviewRecordMissing:
        return NotDone()
    if not isinstance(card.source, review_items.QuestionSource):
        return NotDone()
    row = answer_sources.saved_conversation_item(card.source.record)
    return NotDone() if row is None else _conversation_item(root, row, attempt)


def _conversation_item(root: Path, row: list_records.ScannedListRow, attempt: str) -> Receipt:
    if row.item.conversation is None:
        return NotDone()
    request = "review/" + attempt
    for message in row.item.conversation.messages:
        if message.request != request:
            continue
        if message.action is list_exchange.ConversationAction.ASK:
            result = _question(root, row.keeper, row.item, request)
            if not isinstance(result, Done):
                return result
        elif message.intent is not None:
            feedback = the_list.feedback_requests(row.item).get(message.intent.key)
            if feedback is None or feedback.state != "sent":
                return Partly("owner-message")
        return Done({"outcome": "saved", "words_saved": True})
    return NotDone()


def _review(root: Path, attempt: str, *, card: str = "", path: str = "") -> Receipt:
    if not re.fullmatch("[0-9a-f]{32}", attempt):
        return NotDone()
    attempts = serve.ReviewSaveAttempts(root / serve.REVIEW_SAVE_ATTEMPTS_FOLDER)
    # outcome() can settle a delivery. Read only the stored entry.
    _, saved = attempts._record(attempt)  # pyright: ignore[reportPrivateUsage]
    if not isinstance(saved, (serve.ReservedResponseSave, serve.SavedReviewAttempt)):
        return NotDone()
    receipt = saved.confirmed_save() if isinstance(saved, serve.ReservedResponseSave) else saved
    target = receipt.response_delivery
    if isinstance(target, serve.ResponseFeedbackDeliveryTarget):
        if card and target.card_key != card:
            return NotDone()
    if isinstance(receipt.delivery_outcome, (serve.ReviewDeliveryInProgress, serve.ReviewDeliveryFailure)):
        if isinstance(target, serve.ReviewDeliveryRetryAbsent) or not isinstance(receipt.delivery_id, str):
            return Partly("owner-message")
        status = change_page.DeliveryStatus(root)
        outcome = target.native_outcome(status, receipt.delivery_id)
        if not isinstance(outcome, change_page.DeliveryConfirmed):
            if isinstance(saved, serve.ReservedResponseSave) and outcome is serve.ReviewSaveAttemptState.PENDING:
                try:
                    record = update_registration.read_review_question(saved.response_delivery.source)
                except FileNotFoundError:
                    return NotDone()
                if not saved.feedback_saved(record):
                    return NotDone()
            return Partly("owner-message")
        receipt = receipt.with_delivery_result(outcome, receipt.delivery_outcome.failure_attempt)
    if path and isinstance(target, serve.ResponseFeedbackDeliveryTarget):
        page = review_save_bug.SavePage.STUDIO if path == list_page.STUDIO_CARD_PATH else review_save_bug.SavePage.REVIEW
        serve.ReviewLinksHandler.clear_review_save_fault(page)
    return Done({"outcome": "saved", **receipt.reply_fields()})


def _sequence_saved(keeper: staff.StaffId, item: list_records.ListItem, request: str, action: str, words: str) -> bool:
    if action == "sequence-unlink":
        number, group = the_list.shown_sequence_unlink(item.id, words)
        kept = the_list.sequence_links_after_unlink(keeper, group, item.number, number)
        owners = {link.item for link in kept.symmetric_difference(group)}
        return all(_has_request(list_records.load(keeper, f"L{owner}"), request, action) for owner in owners)
    number, rest = the_list._shown_link(words)  # pyright: ignore[reportPrivateUsage]
    if rest[0] == the_list.LinkOrder.AFTER:
        return _has_request(list_records.load(keeper, f"L{number}"), request, action)
    column = list_records.read_related_items(rest[1])
    return any(_has_request(member, request, action)
               for member in the_list._readable_sequence_members(keeper, column))  # pyright: ignore[reportPrivateUsage]


def _list_action(root: Path, fields: dict[str, str], request_id: str) -> Receipt:
    action = fields.get("action", "")
    request = fields.get("request", request_id)
    if "request" in fields:
        prefix, retry = list_page.ListFormRequestPrefix.parse(request)
        request = prefix.format() + retry
    words = fields.get("words", "")
    keeper = staff.StaffId(fields["keeper"])
    item = list_records.load(keeper, fields["id"])
    if action == "delete-picture":
        return _deleted(root, words)
    if action == "question":
        return _question(root, keeper, item, request)
    notice = the_list.feedback_requests(item).get(request)
    extra = the_list.action_words_notice(item, request)
    if (kind := list_page.work_item_kind(action)) is not None:
        tag = the_list.WORK_ITEM_TAGS.get(kind)
        expected = (list_records.ItemType.PROPOSAL if kind is the_list.WorkItemKind.EFFICIENCY
                    else list_records.ItemType(kind.value))
        if item.item_type != expected or (tag is not None and tag not in item.tags):
            return NotDone()
        if kind is the_list.WorkItemKind.TASK and notice is not None and notice.state != "sent":
            return Partly("owner-message")
        return Done({"state": "sent", "delivery_pending": False, "detail_unavailable": True})
    if action == "retry-words" or fields.get("words-status") == "1":
        if not isinstance(extra, list_records.PageFeedback):
            return NotDone()
        if extra.state != "sent" or extra.action_words_unconfirmed:
            return Partly("words")
        result = serve.words_delivery_result(change_page.DeliveryConfirmed())
        if isinstance(extra.priority, list_records.PriorityWordsRequest):
            result.update(priority_request=fields["request"], priority_outcome="saved")
        return Done(result)
    # These saves add their name to the request. Their notice carries the words of the action.
    named = action in ("answer-question", "turn-into")
    if named:
        if not _has_request(item, action + "/" + request, action):
            return NotDone()
        former = the_list.feedback_requests(item).get(request + "-former")
        if former is not None and former.state != "sent":
            return Partly("owner-message")
    elif action != "queue-start" and notice is not None and notice.action != action:
        return NotDone()
    if action == "queue-start" and notice is None:
        if item.state != list_records.ItemState.WORKING:
            return NotDone()
        if not isinstance(item.owner, list_records.UnassignedOwner):
            return Partly("feedback")
    elif action in ("top", "clear-top") and not words:
        producer = staff.snapshot().by_id(item.producer)
        if producer is None:
            return NotDone()
        current = producer.top_item
        if (isinstance(current, staff.TopItem) and current.number == item.number) != (action == "top"):
            return NotDone()
    elif action == "add-tag":
        if list_records.Tag(words) not in item.tags:
            return NotDone()
    elif action == "remove-tag":
        if not list_page.TagRemoval(request, list_records.Tag(words)).recover_removed_tags(item):
            return NotDone()
    elif action == "top":
        if not isinstance(extra, list_records.PageFeedback):
            return NotDone()
        if not extra.can_deliver():
            return Partly("priority")
    elif action in ("sequence-add", "sequence-unlink") and words:
        if not _sequence_saved(keeper, item, request, action, words):
            return NotDone()
    elif notice is None and not named and not _has_request(item, request, action):
        return NotDone()
    if action in ("add-to-queue", "work-on-now") and not isinstance(item.owner, list_records.UnassignedOwner):
        # A stop between the item and the queue leaves one of them old. The next send repairs it.
        queued = item.id in queue_order.read(item.owner)
        if (item.state is list_records.ItemState.QUEUED and not queued
                or item.state is list_records.ItemState.WORKING and queued):
            return NotDone()
    if notice is not None and notice.state != "sent":
        return Partly("owner-message")
    if isinstance(extra, list_records.PageFeedback) and (extra.state != "sent" or extra.action_words_unconfirmed):
        return Partly("words")
    if action in org_chart.QUEUE_ACTIONS:
        return Done({"state": "saved", "delivery_pending": False})
    state = "saved" if action in ("top", "clear-top", "add-tag", "remove-tag", "not works") else "sent"
    reply: dict[str, object] = {"state": state, "delivery_pending": False, "detail_unavailable": True}
    if action == "read":
        reply.update(state="read", words_saved=True)
    if action == "not works":
        reply["not_fixed_receipt"] = {"request": request, "state": "delivered"}
    if action == "top" and words:
        reply.update(priority_request=fields["request"], priority_outcome="saved")
    if isinstance(extra, list_records.PageFeedback) and not named and action not in ("work-on-now", "not works"):
        reply.update(serve.words_delivery_result(change_page.DeliveryConfirmed()))
    return Done(reply)


def _has_request(item: list_records.ListItem, request: str, action: str) -> bool:
    expected = "park" if action in the_list.ScheduleOperation else action
    for entry in reversed(item.log):
        saved = entry.what
        if isinstance(saved, list_records.UnparkNoChangeReceipt):
            saved = saved.request
        if isinstance(saved, list_records.PageRequest) and saved.request == request:
            if action in the_list.ScheduleOperation:
                return saved.action == expected and saved.words.startswith('["' + action + '",')
            return saved.action == expected
    return False


def _question(root: Path, keeper: staff.StaffId, item: list_records.ListItem, request: str) -> Receipt:
    message = list_question_delivery.saved_question(item, request)
    identity = message.local_question if message else next((
        entry.what.question_id for entry in item.log if isinstance(entry.what, list_records.QuestionRequestReceipt)
        and entry.what.request.request == request), "")
    if not identity:
        return NotDone()
    for question in item.questions:
        if (question.question_id == identity and question.answer is None
                and (item.state is not list_records.ItemState.CLOSED
                     or identity in the_list.waiting_work_questions(item.conversation, item.closed))):
            target = list_question_delivery.list_question_target(keeper, item, question.recipient_id(keeper))
            if not _accepted(root, target.saved(question)):
                return Partly("owner-message")
    return Done({"state": "saved", "delivery_pending": False, "detail_unavailable": True})


def _accepted(root: Path, saved: change_page.SavedQuestionDelivery) -> bool:
    view = change_page.published_question_delivery_view(change_page.DeliveryStatus(root), saved)
    return isinstance(view, change_page.QuestionDeliveryAccepted)


def _go(root: Path, fields: dict[str, str], no: bool, request_id: str) -> Receipt:
    keeper = staff.StaffId(fields["keeper"])
    item = list_records.load(keeper, fields["id"])
    ask = next((row for row in item.asks if row.ask_id == fields["ask"]), None)
    if ask is None:
        return NotDone()
    delivery = serve.words_delivery_result(change_page.DeliveryConfirmed())
    reads_delivery = fields.get("delivery-mode") in ("retry", "status")
    if no:
        if not isinstance(ask.status, list_records.GoClosedNo):
            return NotDone()
        team = ask.target if isinstance(ask.team, list_records.NoGoDetails) else ask.team
        source = list_records.folder(keeper) / f"{item.id}.md"
        key = change_page.review_delivery_key(source, item.id, ask.ask_id + "-no")
        return (Done(delivery if reads_delivery else {"state": "closed"}) if staff.delivery_recorded(team, key)
                else Partly("owner-message"))
    if (send_hold.valid_hold_id(request_id) and not fields.get("delivery-mode") and not fields.get("words", "").strip()
            and ask.go_id != send_hold.action_id(request_id)):
        return NotDone()
    if not ask.go_id:
        return NotDone()
    if "answer" in fields and (not isinstance(ask.status, list_records.ChoiceAnswered)
                               or ask.status.answer != fields["answer"]):
        return NotDone()
    if list_page.go_lost(root, ask):
        # A wait cannot bring the record back. The page reads this answer and sends its words again.
        if fields.get("delivery-mode") in ("retry", "status"):
            return Done(dict(serve.LOST_GO_WORDS))
        return Done({"state": "sent", "detail_unavailable": True,
                     **({"saved_answer": fields["answer"]} if "answer" in fields else {}),
                     **(serve.LOST_GO_WORDS if fields.get("words", "").strip() else {})})
    entry = go_ledger.read(root, ask.go_id)
    if entry["ask"] != ask.ask_id or entry["item"] != f"{keeper}/{item.id}":
        return NotDone()
    if entry.get("feedback", "") != fields.get("words", "").strip():
        return NotDone()
    notice = the_list.feedback_requests(item).get(the_list.go_next_step_request(ask.go_id))
    if notice is not None and notice.state != "sent":
        return Partly("owner-message")
    if not all(entry["sent"].values()) or entry.get("words_unconfirmed"):
        return Partly("owner-message")
    if reads_delivery:
        return Done(delivery)
    reply: dict[str, object] = {"state": "sent", "detail_unavailable": True}
    if "answer" in fields:
        reply["saved_answer"] = fields["answer"]
    if entry.get("feedback"):
        reply.update(delivery)
    return Done(reply)


def _build_move(request: str) -> Receipt:
    try:
        state = admission_state.read_state(store.root() / "admission")
    except FileNotFoundError:
        return NotDone()
    entry = state.ledger.get("queue-move:" + request)
    if entry is None or not isinstance(entry.reply, (admission_wire.QueueMoved, admission_wire.QueueMoveConflict)):
        return NotDone()
    response = cast(dict[str, object], json.loads(admission_wire.encode_record(entry.reply)))
    if isinstance(entry.reply, admission_wire.QueueMoveConflict):
        return Done(response, 409)
    response["answered_at"] = entry.ended_at
    return Done(response)


def _filing(root: Path, request: str, *, pictures: bool = False) -> Receipt:
    folder = review_submissions._request_folder(request)  # pyright: ignore[reportPrivateUsage]
    filing = review_submissions._draft_filing(folder, repair_index=False)  # pyright: ignore[reportPrivateUsage]
    if isinstance(filing, review_submissions.NativeDraftAwaitingReceipt):
        return Partly("filing-receipt")
    if isinstance(filing, review_submissions.ClaimedDraft):
        target = filing.destination
        if isinstance(target, review_submissions.ListItemDestination):
            keeper = target.claim.keeper
            if (list_records.folder(keeper) / f"{target.id}.md").is_file():
                draft = list_records.load(keeper, target.id).new_item_draft_id
                if isinstance(draft, review_submissions.NewItemDraft) and draft.id.value == folder.name:
                    return Partly("filing-receipt")
        else:
            located = review_submissions.locate_native_submission(target.address, target, search_stores=False)
            if isinstance(located, review_submissions.LocatedSubmission):
                return Partly("filing-receipt")
        return NotDone()
    if not isinstance(filing, review_submissions.FiledDraft):
        return NotDone()
    saved = filing.destination
    if isinstance(saved, review_submissions.ListItemDestination):
        local = review_submissions._read_location_hint(folder, receipt_only=True)  # pyright: ignore[reportPrivateUsage]
        if (isinstance(local, review_submissions.ListItemDestination)
                and (local.id, local.payload_hash) == (saved.id, saved.payload_hash)):
            saved = local
        if saved.pending_notices:
            return Partly("owner-message")
        keeper = saved.claim.keeper
        notice = the_list.feedback_requests(list_records.load(keeper, saved.id)).get(request)
        if notice is not None and notice.state != "sent":
            return Partly("assignee-message")
        return Done({"id": saved.id, "list_key": f"{keeper}/{saved.id}", "readback": saved.claim.readback,
                     "receipt": new_item.filing_receipt(saved.claim.assignment, saved.id),
                     "notice_warning": saved.claim.notice_warning})
    located = review_submissions.locate_native_submission(saved.address, saved, search_stores=False)
    if not isinstance(located, review_submissions.LocatedSubmission):
        return NotDone()
    submission = located.saved()
    moved = review_actions.moved_first_notice(submission)
    if moved is review_actions.MovedNotice.PENDING or (
            moved is review_actions.MovedNotice.ABSENT and (folder / "first-message.json").is_file()):
        return Partly("owner-message")
    status = change_page.DeliveryStatus(root)
    for row in (saved.request_id, saved.request_id + change_page.ASSIGNEE_ROW_SUFFIX):
        source = review_actions.submission_delivery_path(submission, status, row)
        page = status.metadata_page(change_page.ReviewPage(source, source.parent, (row,), ""))
        if isinstance(page, change_page.ReviewMessagePage):
            if not page.delivery_confirmed():
                return Partly("owner-message") if row == saved.request_id else Partly("assignee-message")
        elif moved is review_actions.MovedNotice.SENT and row != saved.request_id:
            assignment = submission.details.assignment
            if isinstance(assignment, new_item_dialog.ChosenAssignee) and assignment.id != submission.owner:
                return Partly("assignee-message")
    reply: dict[str, object] = {"id": saved.id, "key": review_items.submission_review_key(submission), "reply_owner": submission.owner,
                                **review_actions.submission_list_receipt(submission, staff.snapshot())}
    if pictures:
        reply["picture_submission"] = submission.key
    return Done(reply)


def _deleted(root: Path, identity: str) -> Receipt:
    if not image_store.IDENTITY.fullmatch(identity) or not image_store.is_removed(images.images_root(root) / identity):
        return NotDone()
    return Done({"state": "saved", "delivery_pending": False})


def _picture(root: Path, fields: dict[str, str], *, pictures: bool = False) -> Receipt:
    action, identity = fields["action"], fields["image"]
    if not image_store.IDENTITY.fullmatch(identity):
        return NotDone()
    directory = images.images_root(root)
    folder = directory / identity
    if action == "delete":
        return Done({"state": "done"}) if image_store.is_removed(folder) else NotDone()
    if action == "question":
        record = image_store.read_record(folder)
        if "list_item" in record:
            attempt = fields.get("question_request", "")
            if not attempt:
                return NotDone()
            keeper = (staff.StaffId(record["list_keeper"]) if "list_keeper" in record
                      else the_list.image_list_folder_keeper(record["list_item"]))
            request = list_exchange.work_prefix("image/" + identity) + hashlib.sha256(attempt.encode()).hexdigest()
            result = _question(root, keeper, list_records.load(keeper, record["list_item"]), request)
            return Done({"state": "done"}) if isinstance(result, Done) else result
        for row in reversed(record.get("questions", [])):
            if row["answer"] is None and row["words"] == fields.get("feedback", "").strip():
                target = change_page.image_question_target(folder / image_store.RECORD, record)
                if not _accepted(root, target.saved(question_record.read(row))):
                    return Partly("owner-message")
                return Done({"state": "done"})
        return NotDone()
    try:
        answers = image_store.read_answers(directory, identity)
    except FileNotFoundError:
        return NotDone()
    draft = image_store.AnswerDraft(action, fields.get("feedback", "").strip(), fields.get("feedback_round"))
    for key, answer in answers["attempts"].items():
        if action in ("check", "retry"):
            if key != fields.get("retry_key"):
                continue
        elif not draft.matches(folder, answers, answer, key.partition("/")[0]):
            continue
        if image_store.answer_needs_delivery(answer):
            return Partly("owner-message")
        return Done({"state": "done", "picture_answer": key} if pictures else {"state": "done"})
    return NotDone()


def _clear(card: str) -> Receipt:
    if card.startswith("action/"):
        key, _ = for_you.action_clear_parts(card)
        cleared = ActionStore().get(key).status != "open"
    elif card.startswith("close-refusal/"):
        owner, filename, episode = for_you.refusal_close_parts(card)
        record = update_registration.read_filed_staff_question(owner, filename, staff.snapshot())
        cleared = (isinstance(record, update_registration.QuestionRecord) and record.status == "closed"
                   and update_registration.staff_question_exchange_id(record.item) == episode)
    else:
        receipt = for_you.rebuild_clear_path(card)
        cleared = receipt is not None and receipt.is_file()
    return Done({}) if cleared else NotDone()


def _setting(fields: dict[str, str]) -> Receipt:
    page, key, value = fields["page"], fields["key"], fields["value"]
    if page == machines_page.PAGE and not key.startswith(("lanes.", "switch.")):
        applied = machines_page.save_applied(key, value, machines_page.state_directory())
        return Done({"state": "saved", "live_value": None}) if applied else NotDone()
    if page == machines_page.PAGE:
        registry = conf.read(limits_view.LANE_SETTINGS_DOCUMENT)
        if key.startswith("switch."):
            key = f"enabled.{machines_page.switch_targets(registry)[key.removeprefix('switch.')]}"
        live = console_tune.build_setting_value(registry, key)
        expected = console_tune.build_value_reader(key)(value)
    else:
        setting = console_tune.SETTINGS.get((page, key))
        if setting is None:
            return NotDone()
        checked = setting.validate(value)
        if isinstance(checked, console_tune.Refused):
            return NotDone()
        expected = format(checked, "f")
        live = conf.read(setting.document).text(key)
    return Done({"state": "saved", "live_value": live}) if live == expected else NotDone()


def _preference(root: Path, fields: dict[str, str]) -> Receipt:
    if "theme" in fields:
        theme = settings_page.theme(root)
        return Done({"theme": theme.value}) if isinstance(theme, settings_page.Theme) and theme == fields["theme"] else NotDone()
    if "studio-closed" in fields:
        shown = settings_page.studio_shows_closed(root)
        return Done({"show_closed": shown}) if fields["studio-closed"] == ("on" if shown else "off") else NotDone()
    if "seconds" in fields:
        config = conf.read("review_links")
        seconds = settings_page.undo_seconds(root, config)
        if str(seconds) != fields["seconds"]:
            return NotDone()
        receipt = settings_page.UNDO_TIME.read(root)
        if isinstance(receipt, settings_page.UndoReceipt) and receipt.current == seconds:
            saved = settings_page.saved_time(receipt, settings_page.undo_range(config), config)
            return Done({**saved, "processing_seconds": 0})
        return Done({"seconds": seconds, "previous": seconds, "remaining_seconds": 0, "hold": "", "processing_seconds": 0})
    if "zone" in fields and user_zone.configured_zone_name() == fields["zone"]:
        name = fields["zone"]
        change = settings_page.ZONE_UNDO.read(root)
        if not isinstance(change, settings_page.UndoReceipt) or change.current != name or not change.previous:
            return NotDone()
        previous, hold, remaining, reason = change.previous, change.undo_id, change.remaining_seconds(), change.reason
        now = datetime.now(UTC)
        return Done({"zone": name, "label": settings_zone.clock_label(name, now), "previous": previous,
                     "previous_label": settings_zone.clock_label(previous, now), "hold": hold,
                     "remaining_seconds": remaining, "reason": reason, "processing_seconds": 0})
    return NotDone()


def _alert(fields: dict[str, str]) -> Receipt:
    alert = next((row for row in registry.alerts() if str(row.number) == fields.get("alert")), None)
    if alert is None:
        return NotDone()
    if "switch" in fields:
        enabled = alerts_page.switch_state(alert, switch.switched_off(), alerts_page.own_settings())
        if enabled is not None and fields["switch"] == ("on" if enabled else "off"):
            return Done({"switch": fields["switch"]})
    elif "duty" in fields:
        receiver = staff.duty_holder(staff.snapshot(), staff.Duty(fields["duty"]))
        if isinstance(receiver, staff.StaffRow) and receiver.id == fields.get("recipient"):
            return Done({"receiver": receiver.name})
    return NotDone()


def _account(root: Path, fields: dict[str, str]) -> Receipt:
    if "key" in fields:
        if conf.read("statusline").values().get(fields["key"]) == fields["value"]:
            return Done({"state": "saved"})
    elif "credit_account" in fields:
        label = fields["credit_account"]
        account = live_settings.credit_use_account(label)
        if isinstance(account, InvalidAccountLabel):
            return NotDone()
        credits = (agent_accounts.claude_credits_setting(label) if account.tool == "claude"
                   else agent_accounts.codex_credits_setting(label))
        if fields["credit_use"] == ("on" if isinstance(credits, agent_accounts.CreditsOn) else "off"):
            return Done({"state": "saved"})
    elif "quota_account" in fields:
        receipt = accounts_page.cleared_quotas(accounts_page.quota_state(root)).get(fields["quota_account"])
        if (receipt and (receipt["level"] == fields["quota_level"] or receipt["level"] is accounts_page.QuotaLevel.URGENT)
                and accounts_page.quota_alert_settings().same_weekly_window(receipt["reset"], fields["quota_reset"])):
            return Done({"state": "saved"})
    elif "context_role" in fields:
        role = fields["context_role"]
        if role not in models_registry.COMPACT_ROLES:
            return NotDone()
        windows = accounts_page.RoleContextWindows.from_registry(models_registry.RegistryReadSnapshot.read().text)
        window = windows.windows.get(role, 0)
        if fields["context_tokens"] == (str(window - accounts_page.CONTEXT_RESERVE) if window else autocompact.AUTO):
            return Done({"state": "saved", "window": window, "notice": accounts_page.context_notice(role, window)})
    elif accounts_page.runs_once({name: [value] for name, value in fields.items()}):
        # No record tells if the action ran, so the server does not run it again.
        return Done({"reason": accounts_page.UNFINISHED_ACTION, "fault": True}, status=409)
    return NotDone()


def _pause(request: pause_actions.Request) -> Receipt:
    record = staff.snapshot()
    root = record.by_id(staff.StaffId(request.target))
    if root is None:
        return NotDone()
    mapping = producer_map.read_rows()
    rows = pause_tree.tree(root, record, mapping)
    if request.verb == "resume" and root.id in pause_tree.paused_descendants(record, mapping):
        rows = (root,)
    members = {row.id: pause_tree.can_run(row) for row in rows if not isinstance(row.exited, staff.Exited)}
    if not members or any(isinstance(row.resume_pending, staff.ResumePending) for row in rows):
        return NotDone()
    if any(running != (request.verb == "resume") for running in members.values()):
        return NotDone()
    if request.verb == "pause" and any(row.id in members and not pause_actions.workers_stopped(row, record)
                                       for row in rows):
        return NotDone()
    return Done({"state": "done", "members": members})
